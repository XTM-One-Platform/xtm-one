"""A bound integration's name reaches only a reader who can see the integration, against PostgreSQL.

The Filigran AI Catalog page, its download, ``GET /agents/{id}/export`` (a
manager's full bundle and a reader's projection) and a fleet spec export all
describe the integrations an agent binds. Each one lists every bound
integration by provider and names it only to a reader who can see it, through
the shared integration rule: an administrator gets every company-managed
integration's name and no colleague's personal one by role, a non-administrator
the ones they own, are shared or may use as company-managed. Each case runs as
an administrator and as a non-administrator.

``integration``-marked; the temporary database is ``tests/scratch_database.py``.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api import deps
from app.api.v1 import agents, public_catalog
from app.core.database import get_db
from app.models.agent import Agent
from app.models.integration import Integration
from app.models.user import User
from app.services.builtin_tools.fleets import build_fleet_tools
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

PERSONAL = "Alice's GitHub"
COMPANY = "Company GitHub"
RESTRICTED = "Restricted GitHub"

#: The names each reader is given when Alice's personal integration is not
#: shared with them.
_NAMED = {
    "owner": {PERSONAL, COMPANY, RESTRICTED},
    "admin": {COMPANY, RESTRICTED},
    "member": {COMPANY},
}


def _expected(who: str, grant: str | None) -> set[str]:
    return _NAMED[who] | ({PERSONAL} if grant else set())


@asynccontextmanager
async def _client(session_factory, user_id: uuid.UUID) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.include_router(public_catalog.router, prefix="/api/v1/public")
    app.include_router(agents.router, prefix="/api/v1/agents")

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
    """Alice's company-managed catalog agent, bound to her personal
    integration, a company-managed one and an ``access_restricted`` one shared
    with nobody. With *grant*, the personal integration is shared with the
    administrator and the member at that tier."""
    async with scratch_database(
        "integration_name_reach", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as scratch:
        async with scratch.sessions() as db:
            people = {
                name: User(email=f"{name}@example.com", hashed_password="x", full_name=name.title(), role=role)
                for name, role in (("owner", "user"), ("admin", "admin"), ("member", "user"))
            }
            db.add_all(people.values())
            await db.flush()
            readers = [str(people["admin"].id), str(people["member"].id)]
            shares = (
                {"shared_user_ids": readers, "shared_user_permissions": dict.fromkeys(readers, grant)}
                if grant
                else {}
            )
            owner = people["owner"].id
            personal = _integration(owner, PERSONAL, **shares)
            company = _integration(owner, COMPANY, is_company_managed=True)
            restricted = _integration(owner, RESTRICTED, is_company_managed=True, access_restricted=True)
            db.add_all([personal, company, restricted])
            await db.flush()
            agent = Agent(
                user_id=owner,
                name="Alice's agent",
                slug=f"alice-{uuid.uuid4().hex[:6]}",
                is_company_managed=True,
                is_public_catalog=True,
                integration_bindings={"github": [str(personal.id), str(company.id), str(restricted.id)]},
            )
            db.add(agent)
            await db.commit()
            ids = {name: user.id for name, user in people.items()} | {"agent": agent.id}
        yield scratch, ids


def _names(entries: list[dict]) -> set[str]:
    """The names a reader was given; every bound integration is still listed
    by its provider."""
    assert [entry["provider"] for entry in entries] == ["github"] * 3, entries
    return {entry["name"] for entry in entries if "name" in entry}


_CASES = [(who, grant) for who in ("admin", "member") for grant in (None, "read_only")] + [("owner", None)]


@pytest.mark.parametrize(("who", "grant"), _CASES)
async def test_the_catalog_page_names_only_what_its_reader_sees(who, grant) -> None:
    async with _world(grant=grant) as (scratch, ids), _client(scratch.sessions, ids[who]) as client:
        response = await client.get(f"/api/v1/public/catalog/agents/{ids['agent']}")
    assert response.status_code == 200, response.text
    assert _names(response.json()["integration_providers"]) == _expected(who, grant)


@pytest.mark.parametrize(("who", "grant"), _CASES)
async def test_the_catalog_download_names_only_what_its_reader_sees(who, grant) -> None:
    async with _world(grant=grant) as (scratch, ids), _client(scratch.sessions, ids[who]) as client:
        response = await client.get(f"/api/v1/public/catalog/agents/{ids['agent']}/download")
    assert response.status_code == 200, response.text
    bundle = response.json()
    assert _names(bundle["integration_providers"]) == _expected(who, grant)
    assert {entry["type"] for entry in bundle["integration_providers"]} == {"github"}


@pytest.mark.parametrize(("who", "grant"), _CASES)
async def test_an_agent_export_names_only_what_its_caller_sees(who, grant) -> None:
    """The administrator and the owner manage the agent and get its full
    bundle; the member gets the reader's projection. Neither path names an
    integration its caller cannot see."""
    async with _world(grant=grant) as (scratch, ids), _client(scratch.sessions, ids[who]) as client:
        response = await client.get(f"/api/v1/agents/{ids['agent']}/export")
    assert response.status_code == 200, response.text
    assert _names(response.json()["integration_providers"]) == _expected(who, grant)


async def _call(user_id: uuid.UUID, tool: str, **args) -> str:
    _defs, executor = build_fleet_tools(str(user_id))
    return await executor.handler(tool)(**args)


@pytest.mark.parametrize("who", ["owner", "admin"])
async def test_a_fleet_spec_export_names_only_what_its_caller_sees(who) -> None:
    """A member agent travels as its bundle to a caller who manages it, the
    administrator included, who still gets no colleague's personal integration
    name. The agent is Alice's own here: her fleet takes no company-managed
    one."""
    async with _world() as (scratch, ids):
        async with scratch.sessions() as db:
            agent = await db.get(Agent, ids["agent"])
            agent.is_company_managed = False
            agent.is_public_catalog = False
            lead = Agent(user_id=ids["owner"], name="Lead", slug=f"lead-{uuid.uuid4().hex[:6]}")
            db.add(lead)
            await db.commit()
            lead_id = lead.id
        created = await _call(
            ids["owner"],
            "create_fleet",
            name="Office",
            orchestrator_agent_id=str(lead_id),
            member_agent_ids=[str(ids["agent"])],
        )
        fleet_id = re.search(r"ID: `([0-9a-f-]{36})`", created)
        assert fleet_id, created
        answer = await _call(ids[who], "export_fleet_spec", fleet_id=fleet_id.group(1))
    spec = re.search(r"```json\n(.*)\n```", answer, re.S)
    assert spec, answer
    (member,) = [m for m in json.loads(spec.group(1))["spec"]["members"] if m["key"].startswith("alice-")]
    assert _names(member["agent"]["integration_providers"]) == _expected(who, None)
