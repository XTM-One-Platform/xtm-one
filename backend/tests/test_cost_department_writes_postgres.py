# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
#
# You may obtain a copy of the License at https://github.com/XTM-One-Platform/xtm-one/blob/master/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Writing an agent's and a fleet's cost department, and re-attributing a window (#6349, slice 2).

The read side (attribution order, rows, migration) lives in
``test_analytics_cost_department_postgres``; this file covers the writes: the
reference a person passes (a name or an id), who may write it, and the admin
tool that walks the stored usage again from a day.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.department import Department, TraceAttributionBackfill
from app.models.user import User
from tests.scratch_database import scratch_database

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_TABLES = [table for table in Base.metadata.sorted_tables if table.name != "embeddings"]


@dataclass
class Tenant:
    sessions: Any
    admin: User
    member: User
    departments: dict[str, uuid.UUID]


@asynccontextmanager
async def _tenant(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Tenant]:
    from app.core import database

    async with scratch_database("cost_department_writes", tables=_TABLES, extensions=("vector",)) as db:
        async with db.engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO platform_settings (id, created_at, updated_at) VALUES (:id, now(), now())"),
                {"id": str(uuid.uuid4())},
            )
        async with db.sessions() as session:
            departments: dict[str, uuid.UUID] = {}
            for name in ("Legal", "Finance"):
                department = Department(name=name)
                session.add(department)
                await session.flush()
                departments[name] = department.id
            admin = User(
                email="admin@example.test", hashed_password="x", full_name="Admin", is_active=True, role="admin"
            )
            member = User(
                email="member@example.test", hashed_password="x", full_name="Member", is_active=True, role="user"
            )
            session.add_all([admin, member])
            await session.commit()
        # The admin tools open their own session from the module's factory.
        monkeypatch.setattr(database, "async_session", db.sessions)
        yield Tenant(db.sessions, admin, member, departments)


async def test_a_cost_department_is_named_by_id_or_name_and_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.departments import resolve_cost_department

    async with _tenant(monkeypatch) as tenant, tenant.sessions() as session:
        legal = tenant.departments["Legal"]
        assert await resolve_cost_department(session, str(legal)) == legal
        assert await resolve_cost_department(session, "  legal ") == legal
        assert await resolve_cost_department(session, "Finance") == tenant.departments["Finance"]
        for clear in (None, "", "none", "CLEAR", "null"):
            assert await resolve_cost_department(session, clear) is None
        with pytest.raises(ValueError, match="Finance, Legal"):
            await resolve_cost_department(session, "Marketing")
        with pytest.raises(ValueError, match="no department matches"):
            await resolve_cost_department(session, str(uuid.uuid4()))


async def _reattribute(user: User, **args: Any) -> str:
    from app.services.builtin_tools.platform_admin import REATTRIBUTE_LLM_USAGE, build_platform_admin_tools

    _defs, handlers = build_platform_admin_tools(str(user.id))
    return str(await handlers[REATTRIBUTE_LLM_USAGE](**args))


async def test_reattribute_llm_usage_is_admin_only_and_bounds_the_rewrite(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _tenant(monkeypatch) as tenant:
        refused = await _reattribute(tenant.member, since="2026-10-26")
        assert refused.startswith("Error 403")
        future = (datetime.now(UTC).date() + timedelta(days=2)).isoformat()
        assert await _reattribute(tenant.admin, since=future) == "Error: since is a past day."
        assert "ISO day" in await _reattribute(tenant.admin, since="26 Oct")

        # A walk that already reached the oldest day takes the window as asked.
        async with tenant.sessions() as session:
            session.add(TraceAttributionBackfill(id=1, completed_at=datetime.now(UTC)))
            await session.commit()
        state = json.loads(await _reattribute(tenant.admin, since="2026-10-26"))
        assert state["started"] is True
        assert state["completed_at"] is None
        assert state["rewrite_requested_at"] is not None
        assert state["rewrite_since"] == "2026-10-26"
        async with tenant.sessions() as session:
            row = await session.get(TraceAttributionBackfill, 1)
            assert row is not None and row.department_rewrite_from == date(2026, 10, 26)
            audit = (
                await session.execute(
                    text("SELECT summary FROM audit_logs WHERE entity_name = 'Departments' ORDER BY created_at DESC")
                )
            ).scalar()
            assert audit == "Applied the department mapping to the stored usage since 2026-10-26"

        # No since: every day again.
        state = json.loads(await _reattribute(tenant.admin))
        assert state["rewrite_since"] is None


def test_cost_department_is_a_customer_layer_field_of_builtins() -> None:
    """The deployment's choice on a built-in agent and fleet, never rewritten by the seed."""
    from app.services.builtin_customer_layer import CUSTOMER_LAYER_FIELDS
    from app.services.fleets import BUILTIN_FLEET_WRITABLE_FIELDS

    assert "cost_department_id" in CUSTOMER_LAYER_FIELDS
    assert "cost_department_id" in BUILTIN_FLEET_WRITABLE_FIELDS


def test_the_tools_advertise_cost_department() -> None:
    from app.services.builtin_tools.platform_admin import REATTRIBUTE_LLM_USAGE, build_platform_admin_tools

    defs, _handlers = build_platform_admin_tools(str(uuid.uuid4()))
    names = {definition.name for definition in defs}
    assert REATTRIBUTE_LLM_USAGE in names
