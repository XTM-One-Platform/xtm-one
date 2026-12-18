"""The agent Adoption view against PostgreSQL, through the real route.

One shared agent, its owner, a group grantee, a user grantee, a grantee who
never used it, one who used it only before the window, a channel sender with no
grant and an anonymous widget visitor: every figure of
``services/agent_adoption`` is checked on those rows, and a ``read_only``
grantee is refused.

``integration``-marked; the temporary database is ``tests/scratch_database.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api import deps
from app.api.v1 import agent_adoption
from app.core.database import get_db
from app.models.agent import Agent
from app.models.chat import Conversation, Message, MessageFeedback
from app.models.group import Group, GroupMember
from app.models.quota import QuotaUsage
from app.models.user import User
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _client(session_factory, user_id: uuid.UUID) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.include_router(agent_adoption.router, prefix="/api/v1/agents")

    async def _get_db():
        async with session_factory() as db:
            yield db

    async def _signed_in(db: AsyncSession = Depends(get_db)) -> User:
        return await db.get(User, user_id)

    app.dependency_overrides[deps.get_current_user] = _signed_in
    app.dependency_overrides[get_db] = _get_db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


def _messages(conversation: Conversation, when: datetime, count: int) -> list[Message]:
    return [
        Message(conversation_id=conversation.id, role="user", content="hi", sequence=i * 2, created_at=when)
        for i in range(count)
    ] + [
        # Answers never count as activity.
        Message(conversation_id=conversation.id, role="assistant", content="ok", sequence=i * 2 + 1, created_at=when)
        for i in range(count)
    ]


async def test_agent_adoption_figures_and_access():
    now = datetime.now(UTC)
    recent = now - timedelta(days=2)
    earlier = now - timedelta(days=10)  # in the previous 7-day window
    long_ago = now - timedelta(days=40)

    async with scratch_database(
        "agent_adoption", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as scratch:
        async with scratch.sessions() as db:
            people = {
                name: User(email=f"{name}@example.com", hashed_password="x", full_name=name.title(), role="user")
                for name in ("owner", "member", "direct", "idle", "lapsed", "sender", "reader")
            }
            db.add_all(people.values())
            await db.flush()
            team = Group(name="Analysts")
            readers = Group(name="Readers")
            db.add_all([team, readers])
            await db.flush()
            for name in ("member", "idle", "lapsed"):
                db.add(GroupMember(group_id=team.id, user_id=people[name].id))
            db.add(GroupMember(group_id=readers.id, user_id=people["reader"].id))
            agent = Agent(
                id=uuid.uuid4(),
                name="Shared",
                user_id=people["owner"].id,
                shared_group_ids=[str(team.id), str(readers.id)],
                shared_group_permissions={str(team.id): "read_only", str(readers.id): "read_only"},
                shared_user_ids=[str(people["direct"].id)],
                shared_user_permissions={str(people["direct"].id): "read_only"},
            )
            other = Agent(id=uuid.uuid4(), name="Other", user_id=people["owner"].id)
            db.add_all([agent, other])
            await db.flush()

            def conversation(user: User | None, *, channel: str = "web", on: Agent = agent) -> Conversation:
                row = Conversation(id=uuid.uuid4(), user_id=user.id if user else None, agent_id=on.id, channel=channel)
                db.add(row)
                return row

            member_web = conversation(people["member"])
            member_slack = conversation(people["member"], channel="slack")
            direct_web = conversation(people["direct"])
            sender_slack = conversation(people["sender"], channel="slack")
            lapsed_web = conversation(people["lapsed"])
            anonymous = conversation(None, channel="web_embed")
            elsewhere = conversation(people["idle"], on=other)
            owner_old = conversation(people["owner"])
            await db.flush()

            rows: list[Message] = []
            rows += _messages(member_web, recent, 5)
            rows += _messages(member_slack, recent, 3)
            rows += _messages(direct_web, recent, 2)
            rows += _messages(sender_slack, recent, 1)
            rows += _messages(anonymous, recent, 4)
            rows += _messages(lapsed_web, earlier, 6)
            rows += _messages(elsewhere, recent, 9)  # another agent: never counted
            rows += _messages(owner_old, long_ago, 1)
            db.add_all(rows)
            await db.flush()

            answer = next(m for m in rows if m.conversation_id == member_web.id and m.role == "assistant")
            direct_answer = next(m for m in rows if m.conversation_id == direct_web.id and m.role == "assistant")
            db.add_all(
                [
                    MessageFeedback(
                        message_id=answer.id, user_id=people["member"].id, rating="positive", comment="Great"
                    ),
                    MessageFeedback(
                        message_id=direct_answer.id, user_id=people["direct"].id, rating="negative", comment=" "
                    ),
                ]
            )
            this_month = now.strftime("%Y-%m")
            db.add_all(
                [
                    QuotaUsage(
                        user_id=people["member"].id,
                        usage_type="agentic",
                        model=None,
                        period=this_month,
                        agent_id=agent.id,
                        count=8,
                    ),
                    QuotaUsage(
                        user_id=people["direct"].id,
                        usage_type="agentic",
                        model=None,
                        period=this_month,
                        agent_id=agent.id,
                        count=2,
                    ),
                    # The per-user aggregate (no agent) and another agent: not this agent's.
                    QuotaUsage(
                        user_id=people["member"].id,
                        usage_type="agentic",
                        model=None,
                        period=this_month,
                        agent_id=None,
                        count=50,
                    ),
                    QuotaUsage(
                        user_id=people["idle"].id,
                        usage_type="agentic",
                        model=None,
                        period=this_month,
                        agent_id=other.id,
                        count=9,
                    ),
                    QuotaUsage(
                        user_id=people["lapsed"].id,
                        usage_type="agentic",
                        model=None,
                        period="2020-01",
                        agent_id=agent.id,
                        count=6,
                    ),
                ]
            )
            await db.commit()
            ids = {name: str(user.id) for name, user in people.items()}

        async with _client(scratch.sessions, people["owner"].id) as client:
            response = await client.get(f"/api/v1/agents/{agent.id}/adoption?period=7d")
        assert response.status_code == 200, response.text
        body = response.json()

        assert body["audience_scope"] == "shared"
        # owner, direct, and the members of both groups.
        assert body["users_with_access"] == 6
        # member, direct and the channel sender; never the anonymous visitor.
        assert body["active_users"] == 3
        assert body["prev_active_users"] == 1
        assert body["active_users_change"] == 2.0
        assert body["new_users"] == 3
        assert body["lapsed_users"] == 2  # lapsed (previous window) and the owner (40 days ago)
        assert body["lifetime_users"] == 5
        # member and direct of the six with access; the sender has no grant.
        assert body["adoption_rate"] == pytest.approx(2 / 6)
        assert body["inactive_users_count"] == 4
        assert {row["user_id"] for row in body["inactive_users"]} == {
            ids["owner"],
            ids["idle"],
            ids["lapsed"],
            ids["reader"],
        }
        lapsed_row = next(row for row in body["inactive_users"] if row["user_id"] == ids["lapsed"])
        assert lapsed_row["last_active_at"] is not None

        assert body["messages"] == 11
        assert body["anonymous_messages"] == 4
        assert body["prev_messages"] == 6
        assert body["conversations"] == 4
        assert body["avg_messages_per_user"] == pytest.approx(11 / 3)

        assert (body["feedback_positive"], body["feedback_negative"], body["feedback_comments"]) == (1, 1, 1)
        assert body["satisfaction_rate"] == 0.5
        assert body["feedback_rate"] == pytest.approx(2 / 11)

        assert body["agentic_executions"] == 10
        assert body["agentic_executions_since"] <= (now - timedelta(days=7)).date().isoformat()

        assert [row["user_id"] for row in body["top_users"]] == [ids["member"], ids["direct"], ids["sender"]]
        top = body["top_users"][0]
        assert (top["messages"], top["conversations"], top["feedback_positive"]) == (8, 2, 1)
        assert [row["user_id"] for row in body["least_active_users"]] == [ids["sender"], ids["direct"], ids["member"]]
        assert body["users_total"] == 3

        channels = {row["channel"]: row for row in body["channels"]}
        assert channels["web"]["messages"] == 7
        assert channels["slack"] == {"channel": "slack", "messages": 4, "conversations": 2, "users": 2}
        assert channels["web_embed"]["users"] == 0

        assert len(body["daily"]) == 8
        assert sum(point["messages"] for point in body["daily"]) == 15  # anonymous messages included
        assert max(point["active_users"] for point in body["daily"]) == 3

        # A read_only grantee sees the agent but not who uses it.
        async with _client(scratch.sessions, people["reader"].id) as client:
            refused = await client.get(f"/api/v1/agents/{agent.id}/adoption")
        assert refused.status_code == 403
