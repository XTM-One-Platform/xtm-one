"""A work item keeps the A2A partner-task scope it was filed in, against a real PostgreSQL.

``create_work_item`` in a partner's task stores the scope in the item's
payload; ``update_work_item`` by a person outside it keeps that scope and
drops the scope keys a writer's payload names. A partner's task scopes an
existing item by writing it, a note included, without making it the partner's.
Marked ``integration``: CI's integration job is the one with a PostgreSQL service.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - every table, for ALL_TABLES
from app.a2a.partner_scope import (
    PARTNER_PRINCIPAL_PAYLOAD_KEY,
    PARTNER_TASK_PAYLOAD_KEY,
    PartnerPrincipal,
    partner_task_scope,
    queued_partner_principal,
)
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import work_item as wi_service
from app.services.company_managed_writes import person_writer
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

PARTNER = PartnerPrincipal(exposure_id=uuid.UUID(int=7), client_id="partner-1")
OTHER = PartnerPrincipal(exposure_id=uuid.UUID(int=8), client_id="someone-else")


def _user() -> User:
    return User(id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex[:8]}@test.local", full_name="P", hashed_password="x")


async def _stored(scratch, item_id: str) -> dict:
    async with scratch.sessions() as db:
        return (await db.execute(select(WorkItem.payload).where(WorkItem.id == uuid.UUID(item_id)))).scalar_one()


@pytest.mark.asyncio
async def test_an_item_keeps_the_scope_it_was_filed_in():
    async with scratch_database("wipartner", tables=ALL_TABLES, extensions=("vector",)) as scratch:
        user = _user()
        async with scratch.sessions() as db:
            db.add(user)
            await db.commit()
        uid = str(user.id)
        writer = person_writer(is_admin=False)

        with partner_task_scope(principal=PARTNER):
            created = await wi_service.create_work_item(user_id=uid, title="Check", payload={"k": 1}, writer=writer)
        assert queued_partner_principal(await _stored(scratch, created["id"])) == PARTNER

        forged = {"k": 2, PARTNER_TASK_PAYLOAD_KEY: True, PARTNER_PRINCIPAL_PAYLOAD_KEY: OTHER.as_payload()}
        await wi_service.update_work_item(created["id"], user_id=uid, payload={"k": 2}, writer=writer)
        await wi_service.update_work_item(created["id"], user_id=uid, payload=forged, writer=writer)
        stored = await _stored(scratch, created["id"])
        assert stored["k"] == 2 and queued_partner_principal(stored) == PARTNER


@pytest.mark.asyncio
async def test_any_other_item_takes_a_scope_when_a_partner_task_writes_it():
    async with scratch_database("wipartner", tables=ALL_TABLES, extensions=("vector",)) as scratch:
        user = _user()
        async with scratch.sessions() as db:
            db.add(user)
            await db.commit()
        uid = str(user.id)
        writer = person_writer(is_admin=False)

        forged = {"k": 1, PARTNER_TASK_PAYLOAD_KEY: True, PARTNER_PRINCIPAL_PAYLOAD_KEY: OTHER.as_payload()}
        created = await wi_service.create_work_item(user_id=uid, title="Own", payload=forged, writer=writer)
        assert await _stored(scratch, created["id"]) == {"k": 1}

        await wi_service.update_work_item(created["id"], user_id=uid, title="Own, renamed", writer=writer)
        assert await _stored(scratch, created["id"]) == {"k": 1}

        with partner_task_scope(principal=PARTNER):
            await wi_service.update_work_item(created["id"], user_id=uid, note="Seen", writer=writer)
        # Scoped, but not the partner's: revoking its exposure leaves the owner's item alone.
        noted = await _stored(scratch, created["id"])
        assert noted[PARTNER_TASK_PAYLOAD_KEY] is True and queued_partner_principal(noted) is None
        assert not await wi_service.withdraw_revoked_partner_item(created["id"])

        with partner_task_scope(principal=PARTNER):
            await wi_service.update_work_item(created["id"], user_id=uid, payload={"k": 3}, writer=writer)
        stored = await _stored(scratch, created["id"])
        assert stored["k"] == 3 and queued_partner_principal(stored) is None
        # A read shows the flag alone; the dispatch reads the partner from the row.
        shown = await wi_service.get_work_item(created["id"], user_id=uid)
        assert shown is not None and shown["payload"] == {"k": 3, PARTNER_TASK_PAYLOAD_KEY: True}
        assert await wi_service.stored_partner_scope(created["id"]) == {
            PARTNER_TASK_PAYLOAD_KEY: True,
            PARTNER_PRINCIPAL_PAYLOAD_KEY: None,
        }
