"""Only the owner or an admin changes an agent's share grants and tiers (#4681).

A ``config`` grantee may edit the agent's configuration, but a share field of
its update (its own tier, another grantee's, a new grant, a removal) is refused
with 403 and nothing is written: otherwise it could raise itself to
``config_with_chats`` and read every chat held with the agent. Run on the REST
update against real PostgreSQL.

``integration``-marked and skipped when PostgreSQL is unreachable, like its
neighbours.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api.v1 import agents as agents_api
from app.api.v1.helpers import SHARE_GRANTS_OWNER_ONLY
from app.api.v1.schemas.agent import UpdateAgentRequest
from app.models.agent import Agent
from app.models.group import Group, GroupMember
from app.models.user import User
from tests.test_a2a_hooks_postgres import _temp_database

pytestmark = pytest.mark.integration


def _user(name: str, role: str = "user") -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{name}-{uuid.uuid4().hex[:8]}@example.com",
        full_name=name.title(),
        hashed_password="x",
        role=role,
    )


@pytest.fixture
def _no_audit(monkeypatch):
    async def _noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(agents_api, "log_audit", _noop)


async def _seed(sm):
    async with sm() as db:
        owner, grantee, member, other, admin = (
            _user("owner"),
            _user("grantee"),
            _user("member"),
            _user("other"),
            _user("admin", role="admin"),
        )
        db.add_all([owner, grantee, member, other, admin])
        await db.flush()
        group = Group(name=f"analysts-{uuid.uuid4().hex[:8]}")
        db.add(group)
        await db.flush()
        db.add(GroupMember(group_id=group.id, user_id=member.id))
        agent = Agent(
            user_id=owner.id,
            name="Shared",
            slug=f"shared-{uuid.uuid4().hex[:8]}",
            shared_user_ids=[str(grantee.id), str(other.id)],
            shared_user_permissions={str(grantee.id): "config", str(other.id): "read_only"},
            shared_group_ids=[str(group.id)],
            shared_group_permissions={str(group.id): "config"},
        )
        db.add(agent)
        await db.commit()
        return SimpleNamespace(
            agent=agent.id,
            owner=owner.id,
            grantee=grantee.id,
            member=member.id,
            other=other.id,
            admin=admin.id,
            group=group.id,
        )


async def _put(sm, agent_id, user_id, **fields):
    async with sm() as db:
        user = await db.get(User, user_id)
        return await agents_api.update_agent(
            str(agent_id),
            UpdateAgentRequest(**fields),
            SimpleNamespace(headers={}, client=None),
            user=user,
            db=db,
            _ai_gate=None,
        )


async def _stored(sm, agent_id) -> Agent:
    async with sm() as db:
        return (await db.execute(select(Agent).where(Agent.id == agent_id))).scalar_one()


async def _refused(sm, agent_id, user_id, *, exact: bool = True, **fields) -> None:
    with pytest.raises(HTTPException) as exc:
        await _put(sm, agent_id, user_id, **fields)
    assert exc.value.status_code == 403
    if exact:
        assert exc.value.detail == SHARE_GRANTS_OWNER_ONLY


@pytest.mark.asyncio
async def test_a_config_user_grantee_cannot_raise_its_own_tier(_no_audit):
    async with _temp_database() as sm:
        s = await _seed(sm)
        await _refused(
            sm,
            s.agent,
            s.grantee,
            shared_user_permissions={str(s.grantee): "config_with_chats", str(s.other): "read_only"},
        )
        stored = await _stored(sm, s.agent)
        assert stored.shared_user_permissions[str(s.grantee)] == "config"


@pytest.mark.asyncio
async def test_a_config_group_grantee_cannot_raise_its_group_tier(_no_audit):
    async with _temp_database() as sm:
        s = await _seed(sm)
        await _refused(
            sm,
            s.agent,
            s.member,
            shared_group_permissions={str(s.group): "config_with_chats"},
        )
        stored = await _stored(sm, s.agent)
        assert stored.shared_group_permissions == {str(s.group): "config"}


@pytest.mark.asyncio
async def test_a_config_grantee_cannot_raise_another_grantee_add_or_remove_one(_no_audit):
    async with _temp_database() as sm:
        s = await _seed(sm)
        await _refused(
            sm,
            s.agent,
            s.grantee,
            shared_user_permissions={str(s.grantee): "config", str(s.other): "config_with_chats"},
        )
        # A new grant may meet the sharing.groups capability check first: 403 either way.
        await _refused(
            sm,
            s.agent,
            s.grantee,
            exact=False,
            shared_user_ids=[str(s.grantee), str(s.other), str(s.member)],
        )
        await _refused(sm, s.agent, s.grantee, shared_user_ids=[str(s.grantee)])
        await _refused(sm, s.agent, s.grantee, shared_group_ids=None)
        stored = await _stored(sm, s.agent)
        assert set(stored.shared_user_ids) == {str(s.grantee), str(s.other)}
        assert stored.shared_user_permissions == {
            str(s.grantee): "config",
            str(s.other): "read_only",
        }
        assert stored.shared_group_ids == [str(s.group)]


@pytest.mark.asyncio
async def test_a_config_grantee_still_edits_the_configuration(_no_audit):
    async with _temp_database() as sm:
        s = await _seed(sm)
        response = await _put(sm, s.agent, s.grantee, description="Edited by a config grantee")
        assert response.description == "Edited by a config grantee"
        # A whole form re-sending the grants unchanged (another order) is not a change.
        await _put(
            sm,
            s.agent,
            s.grantee,
            name="Renamed",
            shared_user_ids=[str(s.other), str(s.grantee)],
            shared_user_permissions={str(s.other): "read_only", str(s.grantee): "config"},
        )
        stored = await _stored(sm, s.agent)
        assert stored.name == "Renamed"
        assert stored.shared_user_permissions[str(s.grantee)] == "config"


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["owner", "admin"])
async def test_the_owner_and_an_admin_change_every_tier(_no_audit, who):
    async with _temp_database() as sm:
        s = await _seed(sm)
        caller = s.owner if who == "owner" else s.admin
        await _put(
            sm,
            s.agent,
            caller,
            shared_user_permissions={str(s.grantee): "config_with_chats", str(s.other): "config"},
            shared_group_permissions={str(s.group): "read_only"},
        )
        stored = await _stored(sm, s.agent)
        assert stored.shared_user_permissions == {
            str(s.grantee): "config_with_chats",
            str(s.other): "config",
        }
        assert stored.shared_group_permissions == {str(s.group): "read_only"}
        await _put(sm, s.agent, caller, shared_user_ids=[str(s.grantee)])
        stored = await _stored(sm, s.agent)
        assert stored.shared_user_ids == [str(s.grantee)]
