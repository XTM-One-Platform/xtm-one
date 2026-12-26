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

"""The main department of a person and the administrator's department and quota tools (#6669), against PostgreSQL.

Synthetic tenant of ``test_platform_insights_departments_postgres``: u00 is the
administrator, u01-u12 come from the directory (Engineering), u13-u24 too
(Sales), u25-u32 from the Finance Team rule, u33-u39 are unassigned.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.models.user import User
from app.services.builtin_tools.platform_admin_people import (
    GET_DEPARTMENTS,
    GET_USER_QUOTA,
    SET_MAIN_DEPARTMENT,
    SET_USER_QUOTA,
    UPDATE_DEPARTMENTS,
    build_platform_admin_people_tools,
)
from app.services.tracing.attribution import BASIS_OWNER
from tests import test_analytics_cost_department_postgres as cost
from tests.test_agent_owner_accountability_postgres import _people, _placed
from tests.test_platform_insights_departments_postgres import UNASSIGNED, _client, _tenant

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _empty_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import redis as core_redis
    from app.services import quota

    store = AsyncMock()
    store.get.return_value = None
    store.mget.side_effect = lambda keys, *more: [None] * len([*keys, *more])
    for module in (core_redis, quota):
        monkeypatch.setattr(module, "redis_client", AsyncMock(return_value=store))


def _tools(tenant: Any, user: User, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from app.core import database

    monkeypatch.setattr(database, "async_session", tenant.sessions)
    return build_platform_admin_people_tools(str(user.id))[1]


async def _ask(handler: Any, **args: Any) -> Any:
    answer = str(await handler(**args))
    assert not answer.startswith("Error"), answer
    return json.loads(answer)


async def _summaries(tenant: Any) -> list[str]:
    async with tenant.sessions() as session:
        return list((await session.execute(select(AuditLog.summary).order_by(AuditLog.created_at))).scalars())


async def test_every_tool_refuses_a_person_who_is_not_an_administrator(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _tenant() as tenant:
        tools = _tools(tenant, tenant.people["u26"], monkeypatch)
        calls: dict[str, dict[str, Any]] = {
            GET_DEPARTMENTS: {},
            UPDATE_DEPARTMENTS: {"delete_departments": ["Sales"]},
            SET_MAIN_DEPARTMENT: {"people": ["u26@example.test"], "department": "Sales"},
            GET_USER_QUOTA: {"person": "u26@example.test"},
            SET_USER_QUOTA: {"person": "u26@example.test", "limit": "unlimited"},
        }
        assert set(calls) == set(tools)
        for name, args in calls.items():
            assert str(await tools[name](**args)).startswith("Error 403"), name
        async with _client(tenant, tenant.people["u26"]) as client:
            body = {"people": ["u26@example.test"], "department": "Sales"}
            assert (await client.put("/api/v1/insights/departments/people", json=body)).status_code == 403
        assert await _summaries(tenant) == []


async def test_a_main_department_decides_before_the_directory_and_the_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _tenant() as tenant:
        tools = _tools(tenant, tenant.people["u00"], monkeypatch)
        # u01 from the directory, u25 from a group rule, u33 from nothing.
        people = ["U01@example.test", str(tenant.people["u25"].id), "u33@example.test"]
        answer = await _ask(tools[SET_MAIN_DEPARTMENT], people=people, department="sales")
        assert [(item["email"][:3], item["department"], item["source"]) for item in answer["people"]] == [
            ("u01", "Sales", "main"),
            ("u25", "Sales", "main"),
            ("u33", "Sales", "main"),
        ]
        read = await _ask(tools[GET_DEPARTMENTS], people=True)
        sources = {
            person["email"][:3]: (item["name"], person["source"])
            for item in read["departments"]
            for person in item["people"]
        }
        assert sources["u33"] == ("Sales", "main") and sources["u02"] == ("Engineering", "directory")
        assert sources["u26"] == ("Finance", "groups")
        assert read["unassigned_count"] == len(UNASSIGNED) - 1
        assert "u33@example.test" not in {person["email"] for person in read["unassigned"]}

        # One unknown person: nobody moves.
        refused = await tools[SET_MAIN_DEPARTMENT](
            people=["u34@example.test", "ghost@example.test"], department="Sales"
        )
        assert "ghost@example.test" in str(refused) and "nothing was changed" in str(refused)
        assert "no department" in str(await tools[SET_MAIN_DEPARTMENT](people=people, department="Legal"))
        assert (await _ask(tools[GET_DEPARTMENTS]))["unassigned_count"] == len(UNASSIGNED) - 1

        # Cleared: each source decides again.
        cleared = await _ask(tools[SET_MAIN_DEPARTMENT], people=people, department="none")
        assert [(item["department"], item["source"]) for item in cleared["people"]] == [
            ("Engineering", "directory"),
            ("Finance", "groups"),
            ("Unassigned", None),
        ]
        assert await _summaries(tenant) == [
            "Set the main department of 3 person(s) to 'Sales'",
            "Cleared the main department of 3 person(s)",
        ]


async def test_a_change_of_the_mapping_leaves_the_rest_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _tenant() as tenant:
        tools = _tools(tenant, tenant.people["u00"], monkeypatch)
        before = await _ask(tools[GET_DEPARTMENTS])
        ids = {item["name"]: item["id"] for item in before["departments"]}
        after = await _ask(
            tools[UPDATE_DEPARTMENTS],
            departments=[
                {"name": "marketing", "directory_values": ["Mktg"]},
                {"name": "finance", "rename": "Finance and Legal"},
            ],
            rules=[{"group": "desk a", "department": "marketing", "position": 1}],
        )
        assert {item["name"]: item["directory_values"] for item in after["departments"]} == {
            "Engineering": ["R&D"],
            "Finance and Legal": [],
            "marketing": ["Mktg"],
            "Sales": [],
        }
        # A renamed department keeps its id, so its stored usage and its rules follow.
        renamed = next(item for item in after["departments"] if item["name"] == "Finance and Legal")
        assert renamed["id"] == ids["Finance"]
        assert [(rule["group_name"], rule["department"]) for rule in after["rules"]] == [
            ("Desk A", "marketing"),
            ("Finance Team", "Finance and Legal"),
            ("Platform Engineering", "Engineering"),
        ]
        assert after["settings"] == before["settings"]
        assert after["unassigned_count"] == len(UNASSIGNED) - 2

        # A rule changed without a position keeps its rank; moved, the others close up.
        kept = await _ask(tools[UPDATE_DEPARTMENTS], rules=[{"group": "Desk A", "department": "Sales"}])
        assert [rule["department"] for rule in kept["rules"]] == ["Sales", "Finance and Legal", "Engineering"]
        moved = await _ask(tools[UPDATE_DEPARTMENTS], rules=[{"group": "Desk A", "department": "Sales", "position": 3}])
        assert [rule["group_name"] for rule in moved["rules"]] == ["Finance Team", "Platform Engineering", "Desk A"]

        # A department deleted takes its rules and its main-department people back to the chain.
        await _ask(tools[SET_MAIN_DEPARTMENT], people=["u26@example.test"], department="Sales")
        gone = await _ask(tools[UPDATE_DEPARTMENTS], delete_departments=["Sales"])
        assert [rule["group_name"] for rule in gone["rules"]] == ["Finance Team", "Platform Engineering"]
        async with tenant.sessions() as session:
            assert (await session.get(User, tenant.people["u26"].id)).main_department_id is None

        saved = await _ask(tools[GET_DEPARTMENTS])
        for wrong, said in (
            ({"rules": [{"group": "Nobody", "department": "marketing"}]}, "No group"),
            ({"rules": [{"group": "VPN", "department": "Legal"}]}, "No department"),
            ({"delete_departments": ["Legal"]}, "No department"),
            ({"delete_rules": ["VPN"]}, "No rule"),
            ({"departments": [{"name": "marketing", "rename": "Engineering"}]}, "unique"),
            ({"sources": ["hris"]}, "Sources"),
            ({}, "at least one change"),
        ):
            assert said in str(await tools[UPDATE_DEPARTMENTS](**wrong)), wrong
        assert await _ask(tools[GET_DEPARTMENTS]) == saved


async def test_the_route_sets_a_main_department_and_the_preview_names_it() -> None:
    async with _tenant() as tenant, _client(tenant, tenant.people["u00"]) as client:
        body = {"people": ["u34@example.test"], "department": "Finance"}
        saved = await client.put("/api/v1/insights/departments/people", json=body)
        assert saved.status_code == 200, saved.text
        preview = (await client.get("/api/v1/insights/departments/preview")).json()
        finance = next(item for item in preview["departments"] if item["name"] == "Finance")
        assert {person["source"] for person in finance["users"] if person["email"] == "u34@example.test"} == {"main"}
        # Saving the whole mapping keeps it.
        mapping = (await client.get("/api/v1/insights/departments")).json()
        assert (await client.put("/api/v1/insights/departments", json=mapping)).status_code == 200
        again = (await client.get("/api/v1/insights/departments/preview")).json()
        assert again["unassigned_count"] == len(UNASSIGNED) - 1
        url = "/api/v1/insights/departments/people"
        first = (await client.get(url, params={"limit": 5, "sort": "department", "direction": "desc"})).json()
        assert first["total"] == first["total_all"] == again["user_count"]
        assert [person["department"] for person in first["people"]] == ["Sales"] * 5
        [moved] = (await client.get(url, params={"source": "main"})).json()["people"]
        assert (moved["email"], moved["department"], moved["source"]) == ("u34@example.test", "Finance", "main")
        found = (await client.get(url, params={"search": "U33@", "department": "unassigned"})).json()
        assert (found["total"], found["people"][0]["department_id"]) == (1, None)
        last = (await client.get(url, params={"sort": "department", "limit": 1, "offset": first["total"] - 1})).json()
        assert last["people"][0]["department"] is None
        ghost = {"people": ["ghost@example.test"], "department": "Finance"}
        assert (await client.put("/api/v1/insights/departments/people", json=ghost)).status_code == 422


async def test_the_usage_of_a_person_counts_for_their_main_department(monkeypatch: pytest.MonkeyPatch) -> None:
    async with cost._tenant() as tenant:
        await _people(tenant)
        before = cost._trace(datetime.now(UTC), source="agent-chat", agent_id=tenant.agents["plain"])
        assert _placed((await cost._flush(tenant, before))[before.id]) == (tenant.departments["Office"], BASIS_OWNER)
        tools = _tools(tenant, tenant.admin, monkeypatch)
        await _ask(tools[SET_MAIN_DEPARTMENT], people=[tenant.owner.email], department="Finance")
        after = cost._trace(datetime.now(UTC), source="agent-chat", agent_id=tenant.agents["plain"])
        rows = await cost._flush(tenant, after)
        assert _placed(rows[after.id]) == (tenant.departments["Finance"], BASIS_OWNER)


async def test_a_quota_is_set_read_and_given_back(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import quota

    async with _tenant() as tenant:
        monkeypatch.setattr(quota, "get_xtm_agentic_ceilings", AsyncMock(return_value={"daily": 1000}))
        dropped = AsyncMock()
        monkeypatch.setattr(quota, "invalidate_quota_cache", dropped)
        tools = _tools(tenant, tenant.people["u00"], monkeypatch)
        person = tenant.people["u26"]
        async with tenant.sessions() as session:
            # An emptied type inherits: setting the other one must not turn it into Unlimited.
            (await session.get(User, person.id)).quota_config = {"llm_proxy": {"default": None, "period": "monthly"}}
            await session.commit()

        view = await _ask(tools[SET_USER_QUOTA], person=person.email, limit="800")
        assert (view["override"]["default"], view["override"]["period"]) == (800, "daily")
        assert view["resolved"]["default"] == 800
        async with tenant.sessions() as session:
            assert set((await session.get(User, person.id)).quota_config) == {"agentic"}
        assert await _ask(tools[GET_USER_QUOTA], person=str(person.id)) == view
        dropped.assert_awaited_once_with(person.id)

        for wrong, said in (
            ({"limit": "1001"}, "license limit"),
            ({"limit": "-5"}, "whole number"),
            ({"limit": "10", "period": "hourly"}, "daily or monthly"),
            ({"limit": "10", "person": "ghost@example.test"}, "No person"),
        ):
            assert said in str(await tools[SET_USER_QUOTA](**{"person": person.email, **wrong})), wrong
        assert (await _ask(tools[GET_USER_QUOTA], person=person.email))["override"]["default"] == 800

        unlimited = await _ask(tools[SET_USER_QUOTA], person=person.email, limit="unlimited")
        assert unlimited["override"]["unlimited"] is True
        assert (await _ask(tools[SET_USER_QUOTA], person=person.email, limit="inherit"))["override"] is None
        assert await _summaries(tenant) == [f"Updated quota configuration for '{person.email}'"] * 3
