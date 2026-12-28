"""Work an A2A partner's task schedules, against PostgreSQL: the run, the reach, the revocation."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from app.a2a.partner_scope import (
    PartnerPrincipal,
    current_partner,
    partner_task_scope,
    queued_partner_principal,
)
from app.models.a2a import A2AExposure
from app.services import scheduled_work_item_runner as runner
from app.services import scheduled_work_items as swi
from app.services import work_item as wi_service
from app.services.company_managed_writes import person_writer
from tests.scratch_database import ALL_TABLES, scratch_database

# The ``allowed`` and ``_fresh_leftover_walk`` fixtures come from the module.
from tests.test_scheduled_work_items_postgres import (  # noqa: F401
    _fresh_leftover_walk,
    _item,
    _RecordingTool,
    _schedule,
    _seed,
    _tick,
    _with_tool,
    allowed,
)

pytestmark = pytest.mark.integration


class _ScopeSpy(_RecordingTool):
    """Records the partner each call runs for."""

    def __init__(self) -> None:
        super().__init__()
        self.partners: list[PartnerPrincipal | None] = []

    async def execute_tool(self, call):
        self.partners.append(current_partner())
        return await super().execute_tool(call)


async def _expose(sessions, user, agent) -> PartnerPrincipal:
    async with sessions() as db:
        exposure = A2AExposure(agent_id=agent.id, run_as_user_id=user.id, card_token=uuid.uuid4().hex)
        db.add(exposure)
        await db.commit()
        return PartnerPrincipal(exposure_id=exposure.id, client_id="partner-1")


@pytest.mark.asyncio
async def test_a_partners_item_runs_in_its_scope(allowed, monkeypatch):  # noqa: F811
    tool = _ScopeSpy()
    _with_tool(monkeypatch, tool)
    async with scratch_database("swi", tables=ALL_TABLES, extensions=("vector",)) as scratch:
        user, agent, conversation = await _seed(scratch.sessions)
        partner = await _expose(scratch.sessions, user, agent)
        with partner_task_scope(principal=partner):
            item_id = await _schedule(user, agent, conversation)
        assert queued_partner_principal((await _item(scratch.sessions, item_id)).payload) == partner
        await _tick(scratch.sessions)

        outcome = await runner.execute_scheduled_run(str((await _item(scratch.sessions, item_id)).run_id), attempt=1)

        assert outcome.kind == "done"
        assert tool.partners == [partner]
        assert current_partner() is None


@pytest.mark.asyncio
async def test_a_partner_reaches_its_own_items_only(allowed):  # noqa: F811
    async with scratch_database("swi", tables=ALL_TABLES, extensions=("vector",)) as scratch:
        user, agent, conversation = await _seed(scratch.sessions)
        partner = await _expose(scratch.sessions, user, agent)
        owners = await _schedule(user, agent, conversation)
        with partner_task_scope(principal=partner):
            own = await _schedule(user, agent, conversation)
            listed = await swi.list_scheduled_work_items(user_id=str(user.id))
            assert [item["id"] for item in listed] == [own]
            assert await swi.cancel_scheduled_work_item(owners, user_id=str(user.id)) is None
        with partner_task_scope(principal=PartnerPrincipal(partner.exposure_id, "partner-2")):
            assert await swi.list_scheduled_work_items(user_id=str(user.id)) == []
            assert await swi.cancel_scheduled_work_item(own, user_id=str(user.id)) is None
        assert len(await swi.list_scheduled_work_items(user_id=str(user.id))) == 2


@pytest.mark.asyncio
async def test_a_revoked_exposure_runs_nothing_its_partner_scheduled(allowed, monkeypatch):  # noqa: F811
    tool = _RecordingTool()
    _with_tool(monkeypatch, tool)
    async with scratch_database("swi", tables=ALL_TABLES, extensions=("vector",)) as scratch:
        user, agent, conversation = await _seed(scratch.sessions)
        partner = await _expose(scratch.sessions, user, agent)
        with partner_task_scope(principal=partner):
            item_id = await _schedule(user, agent, conversation)
        await _tick(scratch.sessions)
        async with scratch.sessions() as db:
            await db.execute(
                update(A2AExposure)
                .where(A2AExposure.id == partner.exposure_id)
                .values(revoked_at=datetime.now(UTC) - timedelta(minutes=1))
            )
            await db.commit()

        outcome = await runner.execute_scheduled_run(str((await _item(scratch.sessions, item_id)).run_id), attempt=1)

        assert outcome.kind == "blocked"
        assert tool.calls == []
        assert (await _item(scratch.sessions, item_id)).outcome_code == swi.OUTCOME_PERMISSION


@pytest.mark.asyncio
async def test_a_revoked_partners_work_item_is_cancelled_before_any_run(allowed):  # noqa: F811
    async with scratch_database("swi", tables=ALL_TABLES, extensions=("vector",)) as scratch:
        user, agent, _conversation = await _seed(scratch.sessions)
        partner = await _expose(scratch.sessions, user, agent)
        with partner_task_scope(principal=partner):
            created = await wi_service.create_work_item(
                user_id=str(user.id), title="Filed", writer=person_writer(is_admin=False)
            )
        assert not await wi_service.withdraw_revoked_partner_item(created["id"])
        async with scratch.sessions() as db:
            await db.execute(
                update(A2AExposure).where(A2AExposure.id == partner.exposure_id).values(revoked_at=datetime.now(UTC))
            )
            await db.commit()

        assert await wi_service.withdraw_revoked_partner_item(created["id"])
        assert (await _item(scratch.sessions, created["id"])).status == "cancelled"
