# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#7507: an administrator chooses who an exposed company-managed agent acts as, on a real PostgreSQL."""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.a2a import run_as
from app.a2a.exposure import get_exposure_by_token
from app.a2a.notifications import ACTIVITY_EXPOSED, ACTIVITY_RUN_AS_CHANGED
from app.api.v1 import a2a_admin
from app.models.a2a import A2AExposure
from app.models.activity import Activity
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.audit_log import AuditLog
from app.models.user import User
from app.services.quota import quota_payer
from app.services.run_origin import with_origin
from app.services.tracing.attribution import BASIS_AGENT, BASIS_FLEET
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_a2a_hooks_postgres import _live_exposures, _seed_inbound_integration, _temp_database
from tests.test_analytics_cost_department_postgres import _flush, _run_revision, _tenant, _trace

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "a7507runas1_add_a2a_exposure_run_as_choice.py"
)


@dataclass
class Exposed:
    session: AsyncSession
    seed: User
    admin: User
    reader: User
    agent: Agent
    integration_id: uuid.UUID

    async def live(self) -> A2AExposure:
        (exposure,) = await _live_exposures(self.session, self.agent.id)
        return exposure

    async def notices(self, kind: str) -> list[Activity]:
        rows = await self.session.execute(select(Activity).where(Activity.activity_type == kind))
        return list(rows.scalars())


async def _user(session: AsyncSession, name: str, role: str = "user") -> User:
    user = User(email=f"{name}@example.test", hashed_password="x", full_name=name, is_active=True, role=role)
    session.add(user)
    await session.flush()
    return user


@asynccontextmanager
async def _exposed(monkeypatch: pytest.MonkeyPatch, *, company: bool = True) -> AsyncIterator[Exposed]:
    """A built-in agent of the seed account, exposed to a partner."""
    monkeypatch.setattr(a2a_admin, "external_base", lambda _request: "https://xtm.example")
    async with _temp_database() as sessions, sessions() as session:
        seed = await _user(session, "seed", "admin")
        admin = await _user(session, "admin", "admin")
        reader = await _user(session, "reader")
        integration_id = await _seed_inbound_integration(session, seed.id)
        agent = Agent(
            name="Exposure briefing",
            user_id=seed.id,
            is_company_managed=company,
            integration_bindings={"oauth_a2a": [str(integration_id)]},
        )
        session.add(agent)
        await session.commit()
        yield Exposed(session, seed, admin, reader, agent, integration_id)


async def _choose(it: Exposed, user_id: uuid.UUID, actor: User | None = None) -> a2a_admin.ExposureStatus:
    request: Any = None
    return await a2a_admin.set_run_as(
        it.agent.id, a2a_admin.RunAsUpdate(user_id=user_id), request, it.session, actor or it.admin
    )


async def test_the_choice_keeps_the_card_and_switches_the_owner_reads_off(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _exposed(monkeypatch) as it:
        before = await it.live()
        # Nobody chose: exactly what an exposure was before the feature.
        assert before.run_as_user_id == it.seed.id
        assert before.run_as_chosen_at is None
        assert await run_as.payer_context(it.session, before) == {}
        token, exposure_id = before.card_token, before.id
        before.partner_owner_reads = True
        await it.session.commit()

        status = await _choose(it, it.reader.id)

        after = await it.live()
        assert (after.id, after.card_token) == (exposure_id, token)
        assert after.run_as_user_id == status.run_as_user_id == it.reader.id
        assert after.run_as_chosen_by_user_id == it.admin.id
        assert after.partner_owner_reads is False
        assert (status.can_choose_run_as, status.run_as_chosen) == (True, True)
        # The next task acts as the chosen user, resolved from the same card.
        resolved = await get_exposure_by_token(it.session, token)
        assert resolved is not None and resolved.run_as_user_id == it.reader.id

        notices = await it.notices(ACTIVITY_RUN_AS_CHANGED)
        assert {n.user_id for n in notices} == {it.seed.id, it.reader.id}
        audits = (await it.session.execute(select(AuditLog).where(AuditLog.entity_id == it.agent.id))).scalars()
        (audit,) = [row for row in audits if "run_as_user_id" in (row.details or {})]
        assert audit.details["run_as_user_id"] == {"before": str(it.seed.id), "after": str(it.reader.id)}
        assert audit.details["partner_owner_reads"] == {"before": True, "after": False}

        # The same choice again writes nothing more.
        await _choose(it, it.reader.id)
        assert len(await it.notices(ACTIVITY_RUN_AS_CHANGED)) == 2


async def test_who_may_choose_and_whom(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _exposed(monkeypatch) as it:
        exposure = await it.live()
        cases = [(it.reader, it.reader.id, 403), (it.admin, uuid.uuid4(), 422)]
        for actor, user_id, code in cases:
            with pytest.raises(run_as_refused()) as refused:
                await run_as.choose_run_as(it.session, agent=it.agent, exposure=exposure, actor=actor, user_id=user_id)
            assert refused.value.status == code
        with pytest.raises(HTTPException) as unseen:
            await _choose(it, it.reader.id, actor=it.reader)
        assert unseen.value.status_code == 404
        with pytest.raises(HTTPException) as unknown:
            await _choose(it, uuid.uuid4())
        assert unknown.value.status_code == 422
        assert unknown.value.detail == run_as.INACTIVE_REFUSAL
        assert exposure.run_as_user_id == it.seed.id


def run_as_refused() -> Any:
    from app.services.module_run_as import RunAsRefusedError

    return RunAsRefusedError


async def test_a_personal_agent_always_acts_as_its_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _exposed(monkeypatch, company=False) as it:
        with pytest.raises(HTTPException) as refused:
            await _choose(it, it.reader.id, actor=it.seed)
        assert refused.value.status_code == 409
        assert (await it.live()).run_as_user_id == it.seed.id


async def test_a_module_the_user_lacks_refuses_the_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _check(*_args: object) -> run_as.ModuleCheck:
        return run_as.ModuleCheck(not_connected=("openaev",), blocking=("openaev",))

    async with _exposed(monkeypatch) as it:
        monkeypatch.setattr(run_as, "check_modules", _check)
        with pytest.raises(HTTPException) as refused:
            await _choose(it, it.reader.id)
        assert refused.value.status_code == 400
        assert "OpenAEV" in str(refused.value.detail)
        assert (await it.live()).run_as_user_id == it.seed.id


async def test_the_modules_of_a_user_are_read_before_the_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _check(*_args: object) -> run_as.ModuleCheck:
        return run_as.ModuleCheck(not_connected=("opencrq",), blocking=())

    async def _refused(_bindings: object, user_id: uuid.UUID) -> list[str]:
        return ["openaev"] if user_id == reader_id else []

    async with _exposed(monkeypatch) as it:
        reader_id = it.reader.id
        monkeypatch.setattr(run_as, "check_modules", _check)
        monkeypatch.setattr("app.a2a.partner_modules.modules_without_account", _refused)
        read = await a2a_admin.get_run_as_modules(it.agent.id, it.reader.id, it.session, it.admin)
        assert (read.without_account, read.not_connected, read.blocking) == (["OpenAEV"], ["OpenCRQ"], [])
        in_force = await a2a_admin.get_run_as_modules(it.agent.id, None, it.session, it.admin)
        assert in_force.without_account == []
        for user, user_id, code in ((it.reader, None, 404), (it.admin, uuid.uuid4(), 422)):
            with pytest.raises(HTTPException) as refused:
                await a2a_admin.get_run_as_modules(it.agent.id, user_id, it.session, user)
            assert refused.value.status_code == code


async def test_deactivating_the_chosen_user_stops_the_card_without_a_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _exposed(monkeypatch) as it:
        await _choose(it, it.reader.id)
        exposure = await it.live()
        it.reader.is_active = False
        await it.session.commit()
        assert await get_exposure_by_token(it.session, exposure.card_token) is None
        assert (await it.live()).run_as_user_id == it.reader.id
        request: Any = None
        status = await a2a_admin._status_of(request, it.session, exposure, it.agent, it.admin)
        assert (status.exposed, status.run_as_inactive) == (True, True)
        with pytest.raises(HTTPException) as refused:
            await _choose(it, it.reader.id)
        assert (refused.value.status_code, refused.value.detail) == (422, run_as.INACTIVE_REFUSAL)
        # An administrator puts it back with another active user.
        status = await _choose(it, it.admin.id)
        assert status.run_as_inactive is False
        assert await get_exposure_by_token(it.session, exposure.card_token) is not None


async def test_a_deactivated_owner_is_said_on_a_personal_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _exposed(monkeypatch, company=False) as it:
        request: Any = None
        exposure = await it.live()
        status = await a2a_admin._status_of(request, it.session, exposure, it.agent, it.admin)
        assert status.run_as_inactive is False
        it.seed.is_active = False
        await it.session.commit()
        status = await a2a_admin._status_of(request, it.session, exposure, it.agent, it.admin)
        assert (status.run_as_inactive, status.can_choose_run_as) == (True, False)


@pytest.mark.parametrize("how", ["disabled", "unbound"])
async def test_a_new_exposure_starts_as_the_owner_and_says_the_choice_was_reset(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    async with _exposed(monkeypatch) as it:
        await _choose(it, it.reader.id)
        bindings = dict(it.agent.integration_bindings or {})
        if how == "disabled":
            it.agent.enabled = False
        else:
            it.agent.integration_bindings = {}
        await it.session.commit()
        assert await _live_exposures(it.session, it.agent.id) == []
        it.agent.enabled = True
        it.agent.integration_bindings = bindings
        await it.session.commit()

        fresh = await it.live()
        assert (fresh.run_as_user_id, fresh.run_as_chosen_at) == (it.seed.id, None)
        request: Any = None
        status = await a2a_admin._status_of(request, it.session, fresh, it.agent, it.admin)
        assert status.run_as_reset_from_user_id == it.reader.id
        reset = [n for n in await it.notices(ACTIVITY_EXPOSED) if "was reset" in (n.summary or "")]
        assert {n.user_id for n in reset} == {it.seed.id, it.admin.id}

        # Confirming the owner is a choice too: the reset is no longer said.
        status = await _choose(it, it.seed.id)
        assert status.run_as_reset_from_user_id is None


async def test_the_owner_keeps_paying(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _exposed(monkeypatch) as it:
        await _choose(it, it.reader.id)
        context = {"source": "a2a", **await run_as.payer_context(it.session, await it.live())}
        origin = await run_as.partner_origin(it.session, it.agent, context)
        with with_origin(origin):
            assert await quota_payer(it.session, it.agent, str(it.reader.id)) == str(it.seed.id)
        # A run nobody chose an identity for is charged as before.
        assert (await run_as.partner_origin(it.session, it.agent, {"source": "a2a"})).payer_id is None
        assert run_as.recorded_payer({**context, "source": "schedule"}) is None


async def test_the_cost_stays_on_the_owners_department() -> None:
    async with _tenant() as tenant:
        async with tenant.sessions() as session:
            runs = {}
            for key in ("legal", "finance"):
                partner_run = AssignmentRun(
                    agent_id=tenant.agents[key],
                    user_id=tenant.admin.id,
                    trigger_context={"source": "a2a", run_as.PAYER_KEY: str(tenant.owner.id)},
                )
                session.add(partner_run)
                await session.flush()
                runs[key] = partner_run.id
            for agent_id in tenant.agents.values():
                agent = await session.get(Agent, agent_id)
                # Ownerless for the cost: the case where the acting identity would have been charged.
                agent.is_company_managed = True
                agent.is_builtin = True
            await session.commit()
        now = datetime.now(UTC) - timedelta(minutes=5)
        legal = _trace(now, agent_id=tenant.agents["legal"], assignment_run_id=runs["legal"], user_id=tenant.admin.id)
        finance = _trace(now, agent_id=tenant.agents["finance"], assignment_run_id=runs["finance"])
        rows = await _flush(tenant, legal, finance)
        hop = _trace(
            now + timedelta(seconds=1), source="agent-chat", agent_id=tenant.agents["plain"], parent_trace_id=finance.id
        )
        rows.update(await _flush(tenant, hop))
        placed = {key: (row.department_id, row.department_basis) for key, row in rows.items()}
        assert placed[legal.id] == (tenant.departments["Legal"], BASIS_AGENT)
        # The consulted agent stays where the task it answers is paid.
        assert placed[hop.id] == placed[finance.id]
        assert placed[finance.id] == (tenant.departments["Finance"], BASIS_FLEET)


async def test_the_migration_adds_and_drops_its_columns_twice() -> None:
    spec = importlib.util.spec_from_file_location("a7507runas1", _REVISION)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    async with scratch_database("a7507runas1", tables=ALL_TABLES, extensions=("vector",)) as db:

        async def _columns() -> set[str]:
            async with db.engine.connect() as conn:
                rows = await conn.execute(
                    text("SELECT column_name FROM information_schema.columns WHERE table_name = 'a2a_exposures'")
                )
                return {row.column_name for row in rows} & {"run_as_chosen_at", "run_as_chosen_by_user_id"}

        for step, expected in ((revision.downgrade, 0), (revision.upgrade, 2)):
            await _run_revision(db.engine, step)
            await _run_revision(db.engine, step)
            assert len(await _columns()) == expected
