"""An administrator reaches an integration as any other user does, through the real routes, against PostgreSQL.

A personal integration is the owner's and the people it is shared with: an
administrator reads it only with a grant (``read_only`` reads, ``config``
edits), never by role, and never because an agent they can open binds it (it
is lent through the agent, not shared). Every company-managed integration stays
the administrators' to read and edit, an ``access_restricted`` one included.
The rule is ``helpers.admin_reaches_personal_rows``, read by
``user_visible_filter`` and ``can_manage_as``; each case runs as an
administrator and as a non-administrator in the same place, who get the same
answer.

``integration``-marked; the temporary database is ``tests/scratch_database.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api import deps
from app.api.v1 import integrations
from app.core.database import get_db
from app.models.agent import Agent
from app.models.integration import Integration
from app.models.user import User
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

#: Who reads, and whether that person is an administrator.
_PEOPLE = {"owner": "user", "admin": "admin", "member": "user"}


@asynccontextmanager
async def _client(session_factory, user_id: uuid.UUID) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.include_router(integrations.router, prefix="/api/v1/integrations")

    async def _get_db():
        async with session_factory() as db:
            yield db
            await db.commit()

    async def _signed_in(db: AsyncSession = Depends(get_db)) -> User:
        return await db.get(User, user_id)

    for dependency in (deps.get_current_user, deps.get_current_user_ungated):
        app.dependency_overrides[dependency] = _signed_in
    app.dependency_overrides[get_db] = _get_db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


def _integration(owner: uuid.UUID, name: str, **columns) -> Integration:
    return Integration(user_id=owner, name=name, provider="github", auth_type="api_key", status="connected", **columns)


@asynccontextmanager
async def _world(*, grant: str | None = None):
    """Alice's personal integration, bound to her agent that is shared with the
    administrator and the member; with *grant*, the integration itself is
    shared with both at that tier. Plus a company-managed integration and an
    ``access_restricted`` one shared with nobody."""
    async with scratch_database(
        "integration_admin_reach", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as scratch:
        async with scratch.sessions() as db:
            people = {
                name: User(email=f"{name}@example.com", hashed_password="x", full_name=name.title(), role=role)
                for name, role in _PEOPLE.items()
            }
            db.add_all(people.values())
            await db.flush()
            readers = [str(people["admin"].id), str(people["member"].id)]
            shares = (
                {"shared_user_ids": readers, "shared_user_permissions": dict.fromkeys(readers, grant)}
                if grant
                else {}
            )
            personal = _integration(people["owner"].id, "Alice's GitHub", **shares)
            company = _integration(people["owner"].id, "Company GitHub", is_company_managed=True)
            restricted = _integration(
                people["owner"].id, "Restricted GitHub", is_company_managed=True, access_restricted=True
            )
            db.add_all([personal, company, restricted])
            await db.flush()
            db.add(
                Agent(
                    user_id=people["owner"].id,
                    name="Alice's agent",
                    integration_bindings={"github": [str(personal.id)]},
                    shared_user_ids=readers,
                    shared_user_permissions=dict.fromkeys(readers, "config"),
                )
            )
            await db.commit()
            ids = {name: user.id for name, user in people.items()}
            ids |= {"personal": personal.id, "company": company.id, "restricted": restricted.id}
        yield scratch, ids


def _url(ids: dict, key: str = "personal", suffix: str = "") -> str:
    return f"/api/v1/integrations/{ids[key]}{suffix}"


async def _listed(client: httpx.AsyncClient, scope: str = "all") -> set[str]:
    response = await client.get(f"/api/v1/integrations?scope={scope}")
    assert response.status_code == 200, response.text
    return {row["id"] for row in response.json()}


@pytest.mark.parametrize("who", ["admin", "member"])
async def test_an_unshared_personal_integration_lent_through_an_agent_is_out_of_reach(who) -> None:
    """Bound to an agent the reader configures, never shared with them: every
    per-integration route answers the unknown id's 404, the same to an
    administrator as to anyone, and no list carries it."""
    async with _world() as (scratch, ids), _client(scratch.sessions, ids[who]) as client:
        assert str(ids["personal"]) not in await _listed(client)
        for method, suffix in (
            ("GET", ""),
            ("GET", "/tools"),
            ("GET", "/credentials"),
            ("POST", "/test"),
            ("GET", "/authorize"),
        ):
            response = await client.request(method, _url(ids, suffix=suffix))
            assert response.status_code == 404, (method, suffix, response.text)
            assert response.json() == {"detail": "Integration not found"}
        renamed = await client.put(_url(ids), json={"name": "Taken"})
        assert renamed.status_code == 404, renamed.text
        deleted = await client.delete(_url(ids))
        assert deleted.status_code == 404, deleted.text

    async with _world() as (scratch, ids), _client(scratch.sessions, ids["owner"]) as owner:
        kept = await owner.get(_url(ids))
    assert kept.status_code == 200, kept.text
    assert kept.json()["name"] == "Alice's GitHub"


@pytest.mark.parametrize("who", ["admin", "member"])
async def test_a_read_only_share_reads_and_does_not_edit(who) -> None:
    async with _world(grant="read_only") as (scratch, ids), _client(scratch.sessions, ids[who]) as client:
        assert str(ids["personal"]) in await _listed(client, scope="visible")
        read = await client.get(_url(ids))
        assert read.status_code == 200, read.text
        assert read.json()["can_manage"] is False
        renamed = await client.put(_url(ids), json={"name": "Taken"})
        assert renamed.status_code == 403, renamed.text
        deleted = await client.delete(_url(ids))
        assert deleted.status_code == 403, deleted.text


@pytest.mark.parametrize("who", ["admin", "member"])
async def test_a_config_share_edits(who) -> None:
    async with _world(grant="config") as (scratch, ids), _client(scratch.sessions, ids[who]) as client:
        read = await client.get(_url(ids))
        assert read.status_code == 200, read.text
        assert read.json()["can_manage"] is True
        renamed = await client.put(_url(ids), json={"name": "Renamed"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Renamed"


async def test_an_administrator_keeps_every_company_managed_integration() -> None:
    """Read and edited by an administrator, ``access_restricted`` included; a
    member reads the unrestricted one and edits neither."""
    async with _world() as (scratch, ids):
        async with _client(scratch.sessions, ids["admin"]) as admin:
            assert {str(ids["company"]), str(ids["restricted"])} <= await _listed(admin)
            for key in ("company", "restricted"):
                read = await admin.get(_url(ids, key))
                assert read.status_code == 200, read.text
                assert read.json()["can_manage"] is True
                renamed = await admin.put(_url(ids, key), json={"name": f"Renamed {key}"})
                assert renamed.status_code == 200, renamed.text
        async with _client(scratch.sessions, ids["member"]) as member:
            listed = await _listed(member)
            assert str(ids["company"]) in listed
            assert str(ids["restricted"]) not in listed
            read = await member.get(_url(ids, "company"))
            assert read.status_code == 200, read.text
            assert read.json()["can_manage"] is False
            assert (await member.put(_url(ids, "company"), json={"name": "Taken"})).status_code == 403
            assert (await member.get(_url(ids, "restricted"))).status_code == 404


@pytest.mark.parametrize(("who", "grant"), [("admin", None), ("member", None), ("admin", "read_only")])
async def test_the_agent_names_the_bindings_its_viewer_cannot_open_by_provider_only(who, grant) -> None:
    """A binding that exists and is hidden from the viewer comes back as
    ``{id, provider}``; one they can open, and an id naming no integration
    (kept on save, e.g. after an import), do not."""
    from sqlalchemy import select

    from app.services.integration_credentials import hidden_bound_integrations

    async with _world(grant=grant) as (scratch, ids), scratch.sessions() as db:
        agent = (await db.execute(select(Agent).where(Agent.name == "Alice's agent"))).scalar_one()
        agent.integration_bindings = {
            "github": [str(ids["personal"]), str(ids["company"]), str(uuid.uuid4())]
        }
        viewer = await db.get(User, ids[who])
        hidden = await hidden_bound_integrations(db, agent, viewer.id, group_ids=[], is_admin=viewer.is_admin)
        owners = await hidden_bound_integrations(db, agent, ids["owner"], group_ids=[], is_admin=False)

    assert hidden == ([] if grant else [{"id": str(ids["personal"]), "provider": "github"}])
    assert owners == []
