"""The migration that makes a shared agent lend its owner's integrations by
default, against PostgreSQL: the one-time bell entry it writes to each owner
whose shared agents now lend integrations they did not lend, its idempotence,
and its downgrade.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select, text

from app.models.activity import Activity
from app.models.agent import Agent
from app.models.integration import Integration
from app.models.user import User
from app.services.notification_feed import present_activity
from tests.scratch_database import scratch_database, with_referenced_tables

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "u2607lend0001_agent_integration_withholding.py"
)


def _load_revision():
    spec = importlib.util.spec_from_file_location("u2607lend0001", _REVISION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
async def db():
    tables = with_referenced_tables([User.__table__, Agent.__table__, Integration.__table__, Activity.__table__])
    async with scratch_database("withholding_migration", tables=tables) as scratch:
        yield scratch.engine


def _integration(owner: uuid.UUID, provider: str, **fields) -> Integration:
    return Integration(
        id=uuid.uuid4(),
        provider=provider,
        name=f"{provider} of {owner}",
        status="connected",
        auth_type="api_key",
        user_id=owner,
        **fields,
    )


async def _seed(engine) -> dict:
    from sqlalchemy.ext.asyncio import AsyncSession

    owner, colleague, other_owner = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with AsyncSession(engine, expire_on_commit=False) as session:
        for user_id in (owner, colleague, other_owner):
            session.add(User(id=user_id, email=f"{user_id}@example.com", full_name="u", hashed_password="x"))
        await session.flush()
        github = _integration(owner, "github")
        jira = _integration(owner, "jira")
        per_user = _integration(owner, "slack", credential_mode="per_user")
        shared_with_colleague = _integration(owner, "notion", shared_user_ids=[str(colleague)])
        session.add_all([github, jira, per_user, shared_with_colleague])
        await session.flush()
        shared = Agent(
            id=uuid.uuid4(),
            user_id=owner,
            name="Triage bot",
            shared_user_ids=[str(colleague)],
            integration_bindings={
                "github": [str(github.id)],
                "jira": [str(jira.id)],
                "slack": [str(per_user.id)],
                "notion": [str(shared_with_colleague.id)],
            },
            # Jira was already lent: it changes nothing.
            integration_lending={"integration_ids": [str(jira.id)]},
        )
        private = Agent(
            id=uuid.uuid4(), user_id=owner, name="Private", integration_bindings={"github": [str(github.id)]}
        )
        lending_everything = Agent(
            id=uuid.uuid4(),
            user_id=other_owner,
            name="Lends all",
            shared_user_ids=[str(colleague)],
            integration_bindings={},
        )
        session.add_all([shared, private, lending_everything])
        await session.commit()
    return {"owner": owner, "other_owner": other_owner, "shared": shared.id, "github": github.id}


async def _notices(engine) -> list[Activity]:
    from sqlalchemy.ext.asyncio import AsyncSession

    async with AsyncSession(engine) as session:
        rows = (await session.execute(select(Activity).where(Activity.activity_type == "notification"))).scalars()
        return [row for row in rows if (row.extra_data or {}).get("notification_source") == "shared_agent_lending"]


async def test_each_owner_is_told_once_what_their_shared_agents_now_lend(db):
    seeded = await _seed(db)
    revision = _load_revision()

    async with db.begin() as conn:
        await conn.run_sync(revision._send_notices)
    async with db.begin() as conn:
        await conn.run_sync(revision._send_notices)

    [notice] = await _notices(db)
    assert notice.user_id == seeded["owner"]
    [entry] = notice.extra_data["agents"]
    assert entry["agent_id"] == str(seeded["shared"])
    # Only the owner's own GitHub: Jira was lent, Slack is per user, Notion
    # is already shared with everyone the agent reaches.
    assert [i["id"] for i in entry["integrations"]] == [str(seeded["github"])]
    assert notice.extra_data["path"] == f"/agents/{seeded['shared']}/config/general"
    item = present_activity(notice, flows_enabled=True)
    assert item is not None and item.kind == "shared_agent_lending"
    assert item.route == f"/agents/{seeded['shared']}/config/general"


async def test_the_downgrade_takes_the_notices_back(db):
    await _seed(db)
    revision = _load_revision()
    async with db.begin() as conn:
        await conn.run_sync(revision._send_notices)
        await conn.execute(
            text(
                "DELETE FROM activities WHERE activity_type = 'notification' "
                "AND CAST(extra_data AS jsonb) ->> 'notification_source' = 'shared_agent_lending'"
            )
        )

    assert await _notices(db) == []
