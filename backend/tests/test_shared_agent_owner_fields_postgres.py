"""What a shared agent shows the people it is shared with, and what losing it takes away.

Against PostgreSQL and the agents REST route, as the grantees themselves:

- the public widget token (``web_token``) runs the agent as its owner, so only
  someone who may manage the agent reads it, on the detail and on the list;
- an agent shared with people and no group still names, to whoever may edit
  it, the owner's personal integrations those people would use through it;
- when an agent stops reaching someone (a grant removed, company-managed made
  private, through the REST route or the agent-builder tool; or the person
  leaves a group it is shared with, through the groups route, SCIM or the SSO
  login sync; or that group is deleted), nothing their agents store is
  rewritten: their handover targets and work-item rosters still name it, and
  the next run or turn acting for them skips it, logged with its reason - the
  handover the agent's owner no longer holds grants nothing, the roster drops
  a peer the acting person no longer reaches, a work item for it is refused.
  Sharing it back makes it reachable again, with no repair;
- a shared agent run by someone it is shared with reaches its owner's
  handover peers, files work items for them and offers the roster the acting
  person may open, as before.

``integration``-marked and skips when PostgreSQL is unreachable, like its
neighbours; the temporary database is the shared ``tests/scratch_database.py``.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import app.models  # noqa: F401 - registers every table on Base.metadata
import httpx
import pytest
from app.api import auth_sso, deps
from app.api.v1 import agents as agents_api
from app.api.v1 import assignments as assignments_api
from app.api.v1 import flows as flows_api
from app.api.v1 import groups as groups_api
from app.api.v1 import scim as scim_api
from app.api.v1 import users as users_api
from app.api.v1.helpers import get_user_group_ids
from app.core.database import get_db
from app.models.agent import Agent
from app.models.group import Group, GroupMember
from app.models.integration import Integration
from app.models.user import User
from app.services import work_item as wi_service
from app.services.builtin_tools import (build_agent_builder_tool,
                                        load_work_item_peers)
from app.services.company_managed_writes import agent_writer
from app.services.fleet_runs import active_handover_target_clause
from app.services.fleets import (configured_handover_reach,
                                 handover_peer_clause,
                                 refresh_deprecated_handovers)
from app.tools.base import ToolCall
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_work_item_workspace_scope_postgres import _pointed_at_db

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database(
        "agentownerfields", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as db:
        yield db.sessions


@asynccontextmanager
async def _client(session_factory: async_sessionmaker, user: User) -> AsyncIterator[httpx.AsyncClient]:
    """The agents router, as *user*, on its own session per request."""
    app = FastAPI()
    app.include_router(agents_api.router, prefix="/api/v1/agents")
    app.include_router(groups_api.router, prefix="/api/v1/groups")
    app.include_router(users_api.router, prefix="/api/v1/users")
    app.include_router(assignments_api.router, prefix="/api/v1/assignments")
    app.include_router(flows_api.router, prefix="/api/v1/flows")

    async def _get_db():
        async with session_factory() as db:
            yield db
            await db.commit()

    app.dependency_overrides[deps.get_current_user] = lambda: user
    app.dependency_overrides[get_db] = _get_db
    # The licence gate is not under test here.
    app.dependency_overrides[deps.require_agentic_ai] = lambda: None
    app.dependency_overrides[deps.require_ai_enabled] = lambda: None
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def _tool(caller: User, tool: str, /, **arguments) -> str:
    _, executor = build_agent_builder_tool(None, str(caller.id))
    result = await executor.execute_tool(ToolCall(id=str(uuid.uuid4()), name=tool, arguments=arguments))
    return result.content


async def _user(session, name: str, *, admin: bool = False) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{name.lower()}-{uuid.uuid4().hex[:6]}@example.com",
        full_name=name,
        hashed_password="x",
        role="admin" if admin else "user",
    )
    session.add(user)
    await session.flush()
    return user


async def _group(session, name: str, *members: User, sources: dict[uuid.UUID, str] | None = None) -> Group:
    group = Group(id=uuid.uuid4(), name=name)
    session.add(group)
    await session.flush()
    for member in members:
        source = (sources or {}).get(member.id, "manual")
        session.add(GroupMember(group_id=group.id, user_id=member.id, source=source))
    await session.flush()
    return group


def _agent(owner: User | None, name: str, **fields) -> Agent:
    return Agent(
        id=uuid.uuid4(),
        user_id=owner.id if owner else None,
        name=name,
        slug=f"{name.lower().replace(' ', '-')}-{uuid.uuid4().hex[:6]}",
        persona=f"You are {name}.",
        enabled=True,
        **fields,
    )


def _pointing_at(owner: User | None, name: str, target: Agent, **fields) -> Agent:
    """An agent of *owner* that hands over and files work items to *target*."""
    target_id = str(target.id)
    return _agent(
        owner,
        name,
        handover_agent_ids=[target_id],
        handover_types={target_id: "transfer"},
        handover_conditions={target_id: "When the question is about onboarding."},
        work_item_owner_agent_ids=[target_id],
        **fields,
    )


async def _references(sessions, agent_id: uuid.UUID, target_id: uuid.UUID) -> dict[str, bool]:
    """Which of *agent_id*'s fields still name *target_id*."""
    async with sessions() as session:
        row = await session.get(Agent, agent_id)
        target = str(target_id)
        return {
            "handover_agent_ids": target in (row.handover_agent_ids or []),
            "handover_types": target in (row.handover_types or {}),
            "handover_conditions": target in (row.handover_conditions or {}),
            "work_item_owner_agent_ids": target in (row.work_item_owner_agent_ids or []),
        }


ALL_KEPT = {
    "handover_agent_ids": True,
    "handover_types": True,
    "handover_conditions": True,
    "work_item_owner_agent_ids": True,
}


async def _run_peers(sessions, holder_id: uuid.UUID, person: User) -> set[uuid.UUID]:
    """The handover peers a run or chat turn of *holder_id* acting for *person*
    loads: the composition of the assignment engine's and the chat's peer load."""
    async with sessions() as session:
        holder = await session.get(Agent, holder_id)
        configured = [uuid.UUID(h) for h in holder.handover_agent_ids or []]
        group_ids = await get_user_group_ids(session, person.id)
        granted = await configured_handover_reach(session, holder.id, configured)
        rows = await session.execute(
            select(Agent.id).where(
                Agent.id.in_(configured),
                Agent.enabled.is_(True),
                handover_peer_clause(person.id, group_ids, granted),
                active_handover_target_clause(),
            )
        )
        return set(rows.scalars().all())


async def _roster(sessions, holder_id: uuid.UUID, person: User) -> list[str]:
    """The work-item peers a run of *holder_id* acting for *person* offers."""
    async with sessions() as session:
        roster = list((await session.get(Agent, holder_id)).work_item_owner_agent_ids or [])
    async with _pointed_at_db(sessions):
        return [peer["id"] for peer in await load_work_item_peers(owner_agent_ids=roster, user_id=str(person.id))]


async def _hand_off(sessions, holder_id: uuid.UUID, person: User, owner_agent_id: uuid.UUID) -> dict:
    """*holder_id*'s run acting for *person* files a work item for *owner_agent_id*."""
    async with _pointed_at_db(sessions):
        return await wi_service.create_work_item(
            title="hand-off",
            user_id=str(person.id),
            owner_agent_id=str(owner_agent_id),
            created_by_agent_id=str(holder_id),
            workspace_id=None,
            writer=agent_writer(is_company_managed=False, agent_id=holder_id),
        )


def _skip_reasons(caplog: pytest.LogCaptureFixture, target_id: uuid.UUID) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if str(target_id) in r.getMessage() and ("not granted" in r.getMessage() or "skipped" in r.getMessage())
    ]


async def test_only_a_manager_reads_the_web_token_of_a_shared_agent() -> None:
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            reader = await _user(db, "Reader")
            editor = await _user(db, "Editor")
            agent = _agent(
                sam,
                "Onboarding",
                web_enabled=True,
                web_token="public-widget-token",
                shared_user_ids=[str(reader.id), str(editor.id)],
                shared_user_permissions={str(reader.id): "read_only", str(editor.id): "config"},
            )
            db.add(agent)
            await db.commit()
            agent_id = str(agent.id)

        async with _client(sessions, reader) as client:
            opened = await client.get(f"/api/v1/agents/{agent_id}")
            assert opened.status_code == 200, opened.text
            assert opened.json()["can_manage"] is False
            assert opened.json()["web_enabled"] is True
            assert opened.json()["web_token"] is None
            listed = await client.get("/api/v1/agents")
            assert listed.status_code == 200, listed.text
            row = next(a for a in listed.json() if a["id"] == agent_id)
            assert row["web_token"] is None

        for manager in (editor, sam):
            async with _client(sessions, manager) as client:
                opened = await client.get(f"/api/v1/agents/{agent_id}")
                assert opened.status_code == 200, opened.text
                assert opened.json()["can_manage"] is True
                assert opened.json()["web_token"] == "public-widget-token"


async def test_an_agent_shared_with_people_only_names_the_owners_personal_integrations() -> None:
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            editor = await _user(db, "Editor")
            hubspot = Integration(
                id=uuid.uuid4(), user_id=sam.id, name="Sam's HubSpot", provider="hubspot", is_company_managed=False
            )
            # Already the editor's own through a direct share: left out.
            drata = Integration(
                id=uuid.uuid4(),
                user_id=sam.id,
                name="Sam's Drata",
                provider="drata",
                is_company_managed=False,
                shared_user_ids=[str(editor.id)],
                shared_user_permissions={str(editor.id): "read_only"},
            )
            db.add_all([hubspot, drata])
            await db.flush()
            agent = _agent(
                sam,
                "Sales desk",
                integration_bindings={"hubspot": [str(hubspot.id)], "drata": [str(drata.id)]},
                shared_user_ids=[str(editor.id)],
                shared_user_permissions={str(editor.id): "config"},
            )
            db.add(agent)
            await db.commit()
            agent_id, hubspot_id = str(agent.id), str(hubspot.id)

        async with _client(sessions, editor) as client:
            opened = await client.get(f"/api/v1/agents/{agent_id}")
            assert opened.status_code == 200, opened.text
            assert opened.json()["shared_personal_integrations"] == [
                {"id": hubspot_id, "name": "Sam's HubSpot", "provider": "hubspot"}
            ]


async def test_removing_a_grant_keeps_every_list_and_the_next_run_skips_the_agent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            marie = await _user(db, "Marie")
            admin = await _user(db, "Admin", admin=True)
            soc = await _group(db, "SOC", marie)
            target = _agent(
                sam,
                "Onboarding",
                shared_group_ids=[str(soc.id)],
                shared_group_permissions={str(soc.id): "read_only"},
                shared_user_ids=[str(alice.id)],
                shared_user_permissions={str(alice.id): "read_only"},
            )
            db.add(target)
            await db.flush()
            other = _agent(
                sam, "Other", shared_user_ids=[str(alice.id)], shared_user_permissions={str(alice.id): "read_only"}
            )
            db.add(other)
            await db.flush()
            alices = _pointing_at(alice, "Alice desk", target)
            # Alice's agent also names another agent she keeps.
            alices.handover_agent_ids = [str(target.id), str(other.id)]
            alices.handover_types = {str(target.id): "transfer", str(other.id): "delegate"}
            maries = _pointing_at(marie, "Marie desk", target)
            sams = _pointing_at(sam, "Sam desk", target)
            admins = _pointing_at(admin, "Admin desk", target)
            db.add_all([alices, maries, sams, admins])
            await db.commit()
            target_id, other_id = target.id, other.id
            ids = {"alice": alices.id, "marie": maries.id, "sam": sams.id, "admin": admins.id}

        assert await _run_peers(sessions, ids["alice"], alice) == {target_id, other_id}
        assert await _roster(sessions, ids["alice"], alice) == [str(target_id)]

        # Sam takes Alice's grant away: no agent row changes.
        async with _client(sessions, sam) as client:
            removed = await client.put(f"/api/v1/agents/{target_id}", json={"shared_user_ids": None})
            assert removed.status_code == 200, removed.text
        for holder in ids.values():
            assert await _references(sessions, holder, target_id) == ALL_KEPT
        async with sessions() as session:
            row = await session.get(Agent, ids["alice"])
            assert row.handover_agent_ids == [str(target_id), str(other_id)]
            assert row.handover_types == {str(target_id): "transfer", str(other_id): "delegate"}

        # Alice's next run skips it, with its reason; she keeps the other one.
        caplog.clear()
        assert await _run_peers(sessions, ids["alice"], alice) == {other_id}
        assert await _roster(sessions, ids["alice"], alice) == []
        with pytest.raises(wi_service.OwnerAgentUnreachableError, match="Onboarding"):
            await _hand_off(sessions, ids["alice"], alice, target_id)
        reasons = _skip_reasons(caplog, target_id)
        assert any("deprecated" in r for r in reasons), reasons
        assert any("Work-item peer" in r and "does not reach it" in r for r in reasons), reasons
        assert await _run_peers(sessions, ids["marie"], marie) == {target_id}

        # Alice still edits her agent: re-sending the whole list (as the flow
        # map and the agent page do) keeps the lapsed target, which her agent
        # page flags; a target she never could open is still refused.
        async with _client(sessions, alice) as client:
            resent = await client.put(
                f"/api/v1/agents/{ids['alice']}",
                json={"name": "Alice desk 2", "handover_agent_ids": [str(target_id), str(other_id)]},
            )
            assert resent.status_code == 200, resent.text
            assert resent.json()["handover_agent_ids"] == [str(target_id), str(other_id)]
            read = (await client.get(f"/api/v1/agents/{ids['alice']}")).json()
            # Deprecated, unnamed: Alice may no longer open it.
            assert read["deprecated_handover_agent_ids"] == [str(target_id)]
            assert read["deprecated_handovers"] == [
                {"id": str(target_id), "name": None, "reason": "deprecated", "reached": False}
            ]
            hidden = await client.put(
                f"/api/v1/agents/{ids['alice']}",
                json={"handover_agent_ids": [str(target_id), str(other_id), str(ids["sam"])]},
            )
            assert hidden.status_code == 400, hidden.text
        added = await _tool(
            alice, "update_agent", agent_id=str(ids["alice"]), handover_agent_ids=str(other_id), binding_mode="add"
        )
        assert "updated" in added, added
        assert (await _references(sessions, ids["alice"], target_id))["handover_agent_ids"]

        # Then the group's: Marie's runs follow; the owner and an administrator
        # (who reaches every agent) still reach it.
        async with _client(sessions, sam) as client:
            removed = await client.put(f"/api/v1/agents/{target_id}", json={"shared_group_ids": None})
            assert removed.status_code == 200, removed.text
        assert await _references(sessions, ids["marie"], target_id) == ALL_KEPT
        assert await _run_peers(sessions, ids["marie"], marie) == set()
        assert await _run_peers(sessions, ids["sam"], sam) == {target_id}
        assert await _run_peers(sessions, ids["admin"], admin) == {target_id}

        # Sharing it back is enough: nothing to repair.
        async with _client(sessions, sam) as client:
            shared = await client.put(
                f"/api/v1/agents/{target_id}",
                json={"shared_user_ids": [str(alice.id)], "shared_user_permissions": {str(alice.id): "read_only"}},
            )
            assert shared.status_code == 200, shared.text
        assert await _run_peers(sessions, ids["alice"], alice) == {target_id, other_id}
        assert await _roster(sessions, ids["alice"], alice) == [str(target_id)]
        assert (await _hand_off(sessions, ids["alice"], alice, target_id))["title"] == "hand-off"
        async with _client(sessions, alice) as client:
            read = (await client.get(f"/api/v1/agents/{ids['alice']}")).json()
            assert read["deprecated_handover_agent_ids"] is None
            assert read["deprecated_handovers"] == []


async def test_an_agent_shared_with_a_non_owner_skips_what_its_owner_lost() -> None:
    """Carol runs Alice's agent, shared with her: it lends Alice's handover to
    an agent Carol cannot open while Alice holds it, and nothing once Alice
    loses it."""
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            carol = await _user(db, "Carol")
            target = _agent(
                sam, "Onboarding", shared_user_ids=[str(alice.id)], shared_user_permissions={str(alice.id): "read_only"}
            )
            db.add(target)
            await db.flush()
            alices = _pointing_at(
                alice,
                "Alice desk",
                target,
                shared_user_ids=[str(carol.id)],
                shared_user_permissions={str(carol.id): "read_only"},
            )
            db.add(alices)
            await db.commit()
            target_id, alices_id = target.id, alices.id

        assert await _run_peers(sessions, alices_id, carol) == {target_id}
        assert (await _hand_off(sessions, alices_id, carol, target_id))["title"] == "hand-off"

        async with _client(sessions, sam) as client:
            removed = await client.put(f"/api/v1/agents/{target_id}", json={"shared_user_ids": None})
            assert removed.status_code == 200, removed.text
        assert await _references(sessions, alices_id, target_id) == ALL_KEPT
        assert await _run_peers(sessions, alices_id, carol) == set()
        with pytest.raises(wi_service.OwnerAgentUnreachableError, match="Onboarding"):
            await _hand_off(sessions, alices_id, carol, target_id)


async def test_a_shared_agents_run_by_a_non_owner_reaches_its_peers_as_before() -> None:
    """Regression: Sam's agent, shared with Carol, hands over and files work
    to Sam's private agent; Carol's run reaches it through the configured
    handover, and offers the roster Carol may open."""
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            carol = await _user(db, "Carol")
            peer = _agent(sam, "Peer")
            db.add(peer)
            await db.flush()
            desk = _pointing_at(
                sam,
                "Desk",
                peer,
                shared_user_ids=[str(carol.id)],
                shared_user_permissions={str(carol.id): "read_only"},
            )
            db.add(desk)
            await db.commit()
            peer_id, desk_id = peer.id, desk.id

        for person in (carol, sam):
            assert await _run_peers(sessions, desk_id, person) == {peer_id}, person.full_name
            assert (await _hand_off(sessions, desk_id, person, peer_id))["title"] == "hand-off"
        # The roster offers what the acting person may open.
        assert await _roster(sessions, desk_id, sam) == [str(peer_id)]
        assert await _roster(sessions, desk_id, carol) == []
        assert await _references(sessions, desk_id, peer_id) == ALL_KEPT


async def test_the_agent_builder_removing_a_person_keeps_their_agents_lists() -> None:
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            target = _agent(
                sam,
                "Onboarding",
                shared_user_ids=[str(alice.id)],
                shared_user_permissions={str(alice.id): "read_only"},
            )
            db.add(target)
            await db.flush()
            alices = _pointing_at(alice, "Alice desk", target)
            db.add(alices)
            await db.commit()
            target_id, alices_id = target.id, alices.id

        answer = await _tool(sam, "update_agent", agent_id=str(target_id), users=[str(alice.id)], binding_mode="remove")
        assert "updated: users" in answer, answer
        assert await _references(sessions, alices_id, target_id) == ALL_KEPT
        assert await _run_peers(sessions, alices_id, alice) == set()
        assert await _roster(sessions, alices_id, alice) == []


async def test_making_a_company_managed_agent_private_keeps_every_list() -> None:
    async with _database() as sessions:
        async with sessions() as db:
            admin = await _user(db, "Admin", admin=True)
            marie = await _user(db, "Marie")
            target = _agent(admin, "Onboarding", is_company_managed=True)
            db.add(target)
            await db.flush()
            maries = _pointing_at(marie, "Marie desk", target)
            # A company-managed agent hands over to company-managed agents only.
            company = _pointing_at(admin, "Company desk", target, is_company_managed=True)
            admins = _pointing_at(admin, "Admin desk", target)
            db.add_all([maries, company, admins])
            await db.commit()
            target_id = target.id
            maries_id, company_id, admins_id = maries.id, company.id, admins.id

        assert await _run_peers(sessions, company_id, marie) == {target_id}

        async with _client(sessions, admin) as client:
            made_private = await client.put(f"/api/v1/agents/{target_id}", json={"is_company_managed": False})
            assert made_private.status_code == 200, made_private.text
        for holder in (maries_id, company_id, admins_id):
            assert await _references(sessions, holder, target_id) == ALL_KEPT
        assert await _run_peers(sessions, maries_id, marie) == set()
        # The company-managed agent's handover lapses with the target's tier.
        assert await _run_peers(sessions, company_id, marie) == set()
        assert await _run_peers(sessions, admins_id, admin) == {target_id}

        # The company-managed agent is still edited, the full list re-sent,
        # through the route and the agent builder, and flags the lapsed target.
        async with _client(sessions, admin) as client:
            renamed = await client.put(
                f"/api/v1/agents/{company_id}",
                json={"name": "Company desk 2", "handover_agent_ids": [str(target_id)]},
            )
            assert renamed.status_code == 200, renamed.text
            read = (await client.get(f"/api/v1/agents/{company_id}")).json()
            assert read["deprecated_handovers"] == [
                {"id": str(target_id), "name": "Onboarding", "reason": "deprecated", "reached": True}
            ]
            assert (await client.get(f"/api/v1/agents/{admins_id}")).json()["deprecated_handovers"] == []
        rebound = await _tool(
            admin, "update_agent", agent_id=str(company_id), handover_agent_ids=str(target_id), binding_mode="add"
        )
        assert "updated: handover_agent_ids" in rebound, rebound
        assert (await _references(sessions, company_id, target_id))["handover_agent_ids"]


async def test_a_company_managed_agent_keeps_a_company_managed_target_its_creator_does_not_reach() -> None:
    """An admin writes a company-managed agent's references, so its creator's
    own reach takes nothing from it."""
    async with _database() as sessions:
        async with sessions() as db:
            admin = await _user(db, "Admin", admin=True)
            marie = await _user(db, "Marie")
            soc = await _group(db, "SOC")
            target = _agent(
                admin,
                "Onboarding",
                is_company_managed=True,
                access_restricted=True,
                shared_group_ids=[str(soc.id)],
                shared_group_permissions={str(soc.id): "read_only"},
            )
            db.add(target)
            await db.flush()
            # Created by Marie, who is not in the group.
            company = _pointing_at(marie, "Company desk", target, is_company_managed=True)
            maries = _pointing_at(marie, "Marie desk", target)
            db.add_all([company, maries])
            await refresh_deprecated_handovers(db, holder_ids=[company.id, maries.id])
            await db.commit()
            target_id, company_id, maries_id = target.id, company.id, maries.id

        assert await _run_peers(sessions, company_id, marie) == {target_id}
        assert await _run_peers(sessions, maries_id, marie) == set()
        assert await _references(sessions, maries_id, target_id) == ALL_KEPT


async def test_leaving_a_group_keeps_the_former_members_lists_and_their_runs_skip_the_agent() -> None:
    """Each path a membership ends by: the groups route, SCIM, the SSO sync."""
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            admin = await _user(db, "Admin", admin=True)
            marie = await _user(db, "Marie")
            nina = await _user(db, "Nina")
            omar = await _user(db, "Omar")
            soc = await _group(db, "SOC", marie, nina, omar, sources={nina.id: scim_api.SCIM_SOURCE, omar.id: "saml"})
            target = _agent(
                sam,
                "Onboarding",
                shared_group_ids=[str(soc.id)],
                shared_group_permissions={str(soc.id): "read_only"},
            )
            db.add(target)
            await db.flush()
            people = {person.full_name: person for person in (marie, nina, omar)}
            desks = {name: _pointing_at(person, f"{name} desk", target) for name, person in people.items()}
            db.add_all(desks.values())
            await db.commit()
            target_id, soc_id = target.id, soc.id
            ids = {name: desk.id for name, desk in desks.items()}

        async def _reaches(name: str) -> bool:
            return await _run_peers(sessions, ids[name], people[name]) == {target_id}

        async with _client(sessions, admin) as client:
            removed = await client.delete(f"/api/v1/groups/{soc_id}/members/{marie.id}")
            assert removed.status_code == 204, removed.text
        assert not await _reaches("Marie")
        assert await _reaches("Nina")

        async with sessions() as db:
            group = await db.get(Group, soc_id)
            await scim_api._change_members(db, group, add=[], remove=[str(nina.id)], replace=None)
            await db.commit()
        assert not await _reaches("Nina")
        assert await _reaches("Omar")

        async with sessions() as db:
            assert await auth_sso._sync_user_groups(db, await db.get(User, omar.id), [], False)
            await db.commit()
        assert not await _reaches("Omar")
        for desk in ids.values():
            assert await _references(sessions, desk, target_id) == ALL_KEPT


async def test_a_role_change_deprecates_and_restores_an_administrators_handovers() -> None:
    """An administrator reaches every agent: demoted, their agent's handover
    to an agent they were never given is deprecated; promoted back, active."""
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            admin = await _user(db, "Admin", admin=True)
            lea = await _user(db, "Lea", admin=True)
            target = _agent(sam, "Onboarding")
            db.add(target)
            await db.flush()
            leas = _pointing_at(lea, "Lea desk", target)
            db.add(leas)
            await db.commit()
            target_id, leas_id = target.id, leas.id

        async def _deprecated() -> list | None:
            async with sessions() as session:
                return (await session.get(Agent, leas_id)).deprecated_handover_agent_ids

        async with _client(sessions, admin) as client:
            demoted = await client.put(f"/api/v1/users/{lea.id}/role", json={"role": "user"})
            assert demoted.status_code == 200, demoted.text
        assert await _deprecated() == [str(target_id)]
        assert await _run_peers(sessions, leas_id, lea) == set()
        assert await _references(sessions, leas_id, target_id) == ALL_KEPT

        async with _client(sessions, admin) as client:
            promoted = await client.put(f"/api/v1/users/{lea.id}/role", json={"role": "admin"})
            assert promoted.status_code == 200, promoted.text
        assert await _deprecated() is None
        assert await _run_peers(sessions, leas_id, lea) == {target_id}


async def test_deleting_a_group_keeps_its_members_lists() -> None:
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            admin = await _user(db, "Admin", admin=True)
            marie = await _user(db, "Marie")
            alice = await _user(db, "Alice")
            soc = await _group(db, "SOC", marie, alice)
            target = _agent(
                sam,
                "Onboarding",
                shared_group_ids=[str(soc.id)],
                shared_group_permissions={str(soc.id): "read_only"},
                # Alice keeps her own grant.
                shared_user_ids=[str(alice.id)],
                shared_user_permissions={str(alice.id): "read_only"},
            )
            db.add(target)
            await db.flush()
            maries = _pointing_at(marie, "Marie desk", target)
            alices = _pointing_at(alice, "Alice desk", target)
            db.add_all([maries, alices])
            await db.commit()
            target_id, soc_id = target.id, soc.id
            maries_id, alices_id = maries.id, alices.id

        async with _client(sessions, admin) as client:
            deleted = await client.delete(f"/api/v1/groups/{soc_id}")
            assert deleted.status_code == 204, deleted.text
        assert await _references(sessions, maries_id, target_id) == ALL_KEPT
        assert await _references(sessions, alices_id, target_id) == ALL_KEPT
        assert await _run_peers(sessions, maries_id, marie) == set()
        assert await _run_peers(sessions, alices_id, alice) == {target_id}


async def test_merging_a_uuid_named_group_into_its_named_twin_drops_its_grants() -> None:
    """The SSO sync merges a group named by its IdP id into the group of its
    display name: the merged group's grants go with it, and its members keep
    only what the named group reaches."""
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            marie = await _user(db, "Marie")
            idp_id = str(uuid.uuid4())
            by_id = await _group(db, idp_id, marie)
            soc = await _group(db, "SOC")
            via_id = _agent(
                sam,
                "Onboarding",
                shared_group_ids=[str(by_id.id)],
                shared_group_permissions={str(by_id.id): "read_only"},
            )
            via_name = _agent(
                sam, "Triage", shared_group_ids=[str(soc.id)], shared_group_permissions={str(soc.id): "read_only"}
            )
            db.add_all([via_id, via_name])
            await db.flush()
            to_id = _pointing_at(marie, "Marie desk", via_id)
            to_name = _pointing_at(marie, "Marie triage desk", via_name)
            db.add_all([to_id, to_name])
            await db.commit()
            via_id_id, via_name_id, to_id_id, to_name_id = via_id.id, via_name.id, to_id.id, to_name.id

        async with sessions() as db:
            assert await auth_sso._rename_uuid_groups(db, {idp_id: "SOC"}) == 1
            await db.commit()

        async with sessions() as session:
            assert (await session.get(Agent, via_id_id)).shared_group_ids is None
        assert await _references(sessions, to_id_id, via_id_id) == ALL_KEPT
        assert await _run_peers(sessions, to_id_id, marie) == set()
        assert await _run_peers(sessions, to_name_id, marie) == {via_name_id}


async def test_deactivating_and_reactivating_an_owner_judges_their_shared_agents_handovers_again() -> None:
    from app.services import user_deactivation

    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            carol = await _user(db, "Carol")
            admin = await _user(db, "Admin", admin=True)
            target = _agent(sam, "Onboarding")
            db.add(target)
            await db.flush()
            # Shared, so a deactivation hands it to the administrator.
            desk = _pointing_at(
                alice,
                "Alice desk",
                target,
                shared_user_ids=[str(carol.id)],
                shared_user_permissions={str(carol.id): "read_only"},
            )
            db.add(desk)
            await db.flush()
            await refresh_deprecated_handovers(db, holder_ids=[desk.id])
            await db.commit()
            target_id, desk_id, alice_id, admin_id = target.id, desk.id, alice.id, admin.id

        async def stored() -> tuple[uuid.UUID | None, list | None]:
            async with sessions() as db:
                row = (
                    await db.execute(
                        select(Agent.user_id, Agent.deprecated_handover_agent_ids).where(Agent.id == desk_id)
                    )
                ).one()
                return row.user_id, row.deprecated_handover_agent_ids

        assert await stored() == (alice_id, [str(target_id)])

        async with sessions() as db:
            departing = await db.get(User, alice_id)
            actor = await db.get(User, admin_id)
            await user_deactivation.deactivate_user(db, departing, source="admin", actor=actor, actor_label="Admin")
            await db.commit()
        # The administrator reaches every agent: the handover is active again.
        assert await stored() == (admin_id, None)

        async with sessions() as db:
            returning = await db.get(User, alice_id)
            actor = await db.get(User, admin_id)
            await user_deactivation.reactivate_user(db, returning, source="admin", actor=actor, actor_label="Admin")
            await db.commit()
        assert await stored() == (alice_id, [str(target_id)])


async def test_a_duplicate_keeps_a_deprecated_handover_deprecated_and_a_deleted_target_leaves_the_mark() -> None:
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            target = _agent(sam, "Onboarding")
            db.add(target)
            await db.flush()
            desk = _pointing_at(alice, "Alice desk", target)
            db.add(desk)
            await db.flush()
            await refresh_deprecated_handovers(db, holder_ids=[desk.id])
            await db.commit()
            target_id, desk_id, alice_id, sam_id = target.id, desk.id, alice.id, sam.id

        async with _client(sessions, alice) as client:
            copied = await client.post(f"/api/v1/agents/{desk_id}/duplicate")
            assert copied.status_code in (200, 201), copied.text
        async with sessions() as db:
            copies = (
                (await db.execute(select(Agent).where(Agent.user_id == alice_id, Agent.id != desk_id))).scalars().all()
            )
            assert len(copies) == 1
            # The copy hands over to the target too, deprecated for its owner.
            assert copies[0].handover_agent_ids == [str(target_id)]
            assert copies[0].deprecated_handover_agent_ids == [str(target_id)]

        async with sessions() as db:
            sam_user = await db.get(User, sam_id)
        async with _client(sessions, sam_user) as client:
            deleted = await client.delete(f"/api/v1/agents/{target_id}")
            assert deleted.status_code == 204, deleted.text
        async with sessions() as db:
            desk = await db.get(Agent, desk_id)
            assert not desk.handover_agent_ids
            assert desk.deprecated_handover_agent_ids is None


async def test_the_user_admin_tools_judge_a_members_handovers_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from app.core import database
    from app.services.builtin_tools import build_user_admin_tools

    monkeypatch.setattr("app.services.quota.invalidate_membership_quota_cache", AsyncMock())
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            bob = await _user(db, "Bob")
            admin = await _user(db, "Admin", admin=True)
            soc = await _group(db, "SOC")
            target = _agent(
                sam, "Onboarding", shared_group_ids=[str(soc.id)], shared_group_permissions={str(soc.id): "read_only"}
            )
            db.add(target)
            await db.flush()
            desk = _pointing_at(bob, "Bob desk", target)
            db.add(desk)
            await db.flush()
            await refresh_deprecated_handovers(db, holder_ids=[desk.id])
            await db.commit()
            ids = {"target": target.id, "desk": desk.id, "soc": soc.id, "bob": bob.email, "admin": admin.id}

        @asynccontextmanager
        async def _session():
            async with sessions() as session:
                yield session

        monkeypatch.setattr(database, "async_session", _session)
        _, executor = build_user_admin_tools(user_id=str(ids["admin"]), caller_is_admin=True, agent_name="Assistant")

        async def mark() -> list | None:
            async with sessions() as db:
                return (await db.get(Agent, ids["desk"])).deprecated_handover_agent_ids

        assert await mark() == [str(ids["target"])]
        await executor.handler("add_group_members")(group_id=str(ids["soc"]), users=[ids["bob"]])
        assert await mark() is None
        await executor.handler("remove_group_members")(group_id=str(ids["soc"]), users=[ids["bob"]])
        assert await mark() == [str(ids["target"])]


async def test_the_home_notice_lists_the_agents_an_editor_holds_with_a_deprecated_handover() -> None:
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            carol = await _user(db, "Carol")
            dave = await _user(db, "Dave")
            admin = await _user(db, "Admin", admin=True)
            target = _agent(
                sam, "Onboarding", shared_user_ids=[str(alice.id)], shared_user_permissions={str(alice.id): "read_only"}
            )
            db.add(target)
            await db.flush()
            desk = _pointing_at(
                alice,
                "Alice desk",
                target,
                shared_user_ids=[str(carol.id), str(dave.id)],
                shared_user_permissions={str(carol.id): "config", str(dave.id): "read_only"},
            )
            db.add(desk)
            await db.commit()
            target_id, desk_id = target.id, desk.id

        async with _client(sessions, alice) as client:
            assert (await client.get("/api/v1/agents/deprecated-handovers")).json() == []

        async with _client(sessions, sam) as client:
            removed = await client.put(f"/api/v1/agents/{target_id}", json={"shared_user_ids": None})
            assert removed.status_code == 200, removed.text

        expected = [{"id": str(desk_id), "name": "Alice desk", "count": 1}]
        for editor in (alice, carol):
            async with _client(sessions, editor) as client:
                listed = await client.get("/api/v1/agents/deprecated-handovers")
                assert listed.status_code == 200, listed.text
                assert listed.json() == expected
        # A read-only grantee cannot remove the handover, and an administrator
        # gets the library's three tiers, not every agent.
        for reader in (dave, admin):
            async with _client(sessions, reader) as client:
                assert (await client.get("/api/v1/agents/deprecated-handovers")).json() == []

        # Whoever uses the agent is told which handover is inactive, the
        # target named only for a viewer who may open it.
        async with _client(sessions, dave) as client:
            page = (await client.get(f"/api/v1/agents/{desk_id}")).json()
            assert page["deprecated_handovers"] == [
                {"id": str(target_id), "name": None, "reason": "deprecated", "reached": False}
            ]


async def test_a_run_counts_only_the_deprecated_targets_its_person_may_not_open() -> None:
    from app.services.fleets import run_deprecated_handovers_notice

    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            carol = await _user(db, "Carol")
            # Carol may open the first target, nobody but Sam the second.
            seen = _agent(
                sam, "Seen", shared_user_ids=[str(carol.id)], shared_user_permissions={str(carol.id): "read_only"}
            )
            hidden = _agent(sam, "Hidden")
            db.add_all([seen, hidden])
            await db.flush()
            desk = _agent(
                alice,
                "Alice desk",
                handover_agent_ids=[str(seen.id), str(hidden.id)],
                handover_types={str(seen.id): "delegate", str(hidden.id): "delegate"},
                shared_user_ids=[str(carol.id)],
                shared_user_permissions={str(carol.id): "config"},
            )
            db.add(desk)
            await db.flush()
            await refresh_deprecated_handovers(db, holder_ids=[desk.id])
            await db.commit()
            desk_id, carol_id = desk.id, carol.id

        async with sessions() as db:
            desk = await db.get(Agent, desk_id)
            assert sorted(desk.deprecated_handover_agent_ids) == sorted([str(seen.id), str(hidden.id)])
            # Carol's run still reaches the target she may open.
            assert "One of this agent's handovers is deprecated" in await run_deprecated_handovers_notice(
                db, desk, carol_id, "markdown"
            )
            # A run with no person reaches neither.
            assert "2 of this agent's handovers are deprecated" in await run_deprecated_handovers_notice(
                db, desk, None, "markdown"
            )
            desk.handover_agent_ids = []
            assert await run_deprecated_handovers_notice(db, desk, None, "markdown") == ""


async def test_the_home_notice_ignores_a_mark_whose_target_left_the_configuration() -> None:
    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            target = _agent(sam, "Onboarding")
            db.add(target)
            await db.flush()
            desk = _pointing_at(alice, "Alice desk", target)
            # A mark left behind by a target removed from the handovers.
            desk.handover_agent_ids = []
            desk.deprecated_handover_agent_ids = [str(target.id)]
            db.add(desk)
            await db.commit()

        async with _client(sessions, alice) as client:
            assert (await client.get("/api/v1/agents/deprecated-handovers")).json() == []


async def test_an_administrator_is_named_a_deprecated_target_their_turns_do_not_reach() -> None:
    from app.services.fleets import (deprecated_handover_targets,
                                     run_deprecated_handovers_notice)

    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            admin = await _user(db, "Admin", admin=True)
            hidden = _agent(sam, "Hidden")
            db.add(hidden)
            await db.flush()
            desk = _pointing_at(alice, "Alice desk", hidden)
            db.add(desk)
            await db.flush()
            await refresh_deprecated_handovers(db, holder_ids=[desk.id])
            await db.commit()
            desk_id, admin_id, hidden_id = desk.id, admin.id, hidden.id

        async with sessions() as db:
            desk = await db.get(Agent, desk_id)
            # The administrator may open it, so it is named, but a run acting
            # as them loads only the peers they would see without the bypass.
            assert await deprecated_handover_targets(db, desk, admin_id) == [
                {"id": str(hidden_id), "name": "Hidden", "reason": "deprecated", "reached": False}
            ]
            assert "One of this agent's handovers is deprecated" in await run_deprecated_handovers_notice(
                db, desk, admin_id, "markdown"
            )


async def test_the_assignment_and_flow_pages_warn_for_the_profile_their_runs_act_as() -> None:
    from app.models.assignment import Assignment
    from app.models.flow import Flow

    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            carol = await _user(db, "Carol")
            # Carol may open the target; Alice, whose profile the runs act as, may not.
            target = _agent(
                sam, "Intel", shared_user_ids=[str(carol.id)], shared_user_permissions={str(carol.id): "read_only"}
            )
            db.add(target)
            await db.flush()
            desk = _pointing_at(
                alice,
                "Alice desk",
                target,
                shared_user_ids=[str(carol.id)],
                shared_user_permissions={str(carol.id): "read_only"},
            )
            db.add(desk)
            await db.flush()
            await refresh_deprecated_handovers(db, holder_ids=[desk.id])
            assignment = Assignment(
                id=uuid.uuid4(), agent_id=desk.id, user_id=alice.id, name="Nightly", trigger_type="manual", prompt="go"
            )
            flow = Flow(
                id=uuid.uuid4(),
                user_id=alice.id,
                name="Triage flow",
                graph={"nodes": [], "edges": []},
                shared_user_ids=[str(carol.id)],
                shared_user_permissions={str(carol.id): "read_only"},
            )
            db.add_all([assignment, flow])
            await db.commit()
            ids = {"assignment": assignment.id, "flow": flow.id, "desk": desk.id}

        expected = {"profile_id": str(alice.id), "profile_name": "Alice", "count": 1}
        async with _client(sessions, carol) as client:
            on_assignment = await client.get(f"/api/v1/assignments/{ids['assignment']}/deprecated-handovers")
            assert on_assignment.status_code == 200, on_assignment.text
            assert on_assignment.json() == expected
            on_flow = await client.get(
                f"/api/v1/flows/{ids['flow']}/deprecated-handovers", params={"agent_id": str(ids["desk"])}
            )
            assert on_flow.status_code == 200, on_flow.text
            assert on_flow.json() == expected
        # Sam may not see the agent: neither page answers him.
        async with _client(sessions, sam) as client:
            assert (
                await client.get(f"/api/v1/assignments/{ids['assignment']}/deprecated-handovers")
            ).status_code == 404


async def test_the_assignment_page_judges_the_run_as_user_and_no_one_for_a_platform_health_agent() -> None:
    from app.models.assignment import Assignment

    async with _database() as sessions:
        async with sessions() as db:
            sam = await _user(db, "Sam")
            alice = await _user(db, "Alice")
            bob = await _user(db, "Bob")
            admin = await _user(db, "Admin", admin=True)
            # Alice may open the target, Bob (the run-as user) may not.
            target = _agent(
                sam, "Intel", shared_user_ids=[str(alice.id)], shared_user_permissions={str(alice.id): "read_only"}
            )
            db.add(target)
            await db.flush()
            desk = _pointing_at(alice, "Alice desk", target)
            health = _pointing_at(admin, "Health desk", target, is_company_managed=True, health_role="orchestrator")
            db.add_all([desk, health])
            await db.flush()
            desk.deprecated_handover_agent_ids = [str(target.id)]
            health.deprecated_handover_agent_ids = [str(target.id)]
            run_as = Assignment(
                id=uuid.uuid4(),
                agent_id=desk.id,
                user_id=alice.id,
                run_as_user_id=bob.id,
                name="Nightly",
                trigger_type="manual",
                prompt="go",
            )
            healthy = Assignment(
                id=uuid.uuid4(), agent_id=health.id, user_id=admin.id, name="Sweep", trigger_type="manual", prompt="go"
            )
            db.add_all([run_as, healthy])
            await db.commit()
            ids = {"run_as": run_as.id, "health": healthy.id, "bob": str(bob.id)}

        async with _client(sessions, admin) as client:
            on_run_as = (await client.get(f"/api/v1/assignments/{ids['run_as']}/deprecated-handovers")).json()
            # Judged for Bob, whom the runs act as, though Alice owns the assignment and may open the target.
            assert on_run_as == {"profile_id": ids["bob"], "profile_name": "Bob", "count": 1}
            on_health = (await client.get(f"/api/v1/assignments/{ids['health']}/deprecated-handovers")).json()
            # A Platform Health run nobody started acts as no person.
            assert on_health == {"profile_id": None, "profile_name": None, "count": 1}
