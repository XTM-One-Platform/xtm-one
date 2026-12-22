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

"""Inside an A2A partner task, list_work_items lists that partner's own tickets."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import ClauseElement, ColumnElement, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.work_item as wi_service
from app.a2a import partner_fleet, partner_runs
from app.a2a.partner_runs import _partner_run_tree, partner_fleet_work_items_clause, partner_work_items_clause
from app.a2a.partner_scope import (
    PartnerPrincipal,
    current_partner,
    partner_scoped_payload,
    partner_task_scope,
    queued_partner_principal,
    queued_partner_task,
)
from app.services import coordination_scope
from app.services.builtin_tools import build_work_item_tools
from app.tools.base import ToolCall


def _sql(clause: ClauseElement) -> str:
    pg = postgresql.dialect()  # type: ignore[no-untyped-call]
    return str(clause.compile(dialect=pg, compile_kwargs={"literal_binds": True}))


class TestPartnerWorkItemsClause:
    def test_scoped_by_exposure_and_client_through_the_run_tree(self) -> None:
        partner = PartnerPrincipal(exposure_id=uuid.UUID(int=7), client_id="ctem-orchestrator")
        sql = _sql(select(_partner_run_tree(partner).c.run_id))
        assert "a2a_tasks.exposure_id" in sql
        assert "'ctem-orchestrator'" in sql
        # Spawned runs (a consult that filed the ticket) are in the tree too.
        assert "parent_run_id" in sql

    def test_two_partners_never_share_a_clause(self) -> None:
        exposure = uuid.UUID(int=7)
        one = _sql(select(_partner_run_tree(PartnerPrincipal(exposure_id=exposure, client_id="a")).c.run_id))
        two = _sql(select(_partner_run_tree(PartnerPrincipal(exposure_id=exposure, client_id="b")).c.run_id))
        assert one != two

    def test_the_home_fleet_rides_only_behind_the_exposure_opt_in(self) -> None:
        """#2202: the fleet's items are added under the exposure's opt-in, never the run-as reach."""
        partner = PartnerPrincipal(exposure_id=uuid.UUID(int=7), client_id="ctem-orchestrator")
        sql = _sql(partner_work_items_clause(partner, [uuid.UUID(int=9)]))
        assert "work_items.origin_run_id = any" in sql
        assert "00000000-0000-0000-0000-000000000009" in sql
        assert "a2a_exposures.partner_fleet_reads IS true" in sql
        assert "a2a_exposures.revoked_at IS NULL" in sql
        assert "fleet_members.role = 'member'" in sql
        assert "'00000000-0000-0000-0000-000000000007'" in sql

    def test_the_fleet_clause_is_keyed_by_the_exposure_not_the_client(self) -> None:
        exposure = uuid.UUID(int=7)
        one = _sql(partner_fleet_work_items_clause(PartnerPrincipal(exposure_id=exposure, client_id="a")))
        two = _sql(partner_fleet_work_items_clause(PartnerPrincipal(exposure_id=exposure, client_id="b")))
        # The fleet is the exposed agent's: two clients of one opted-in exposure read the same fleet.
        assert one == two
        assert "work_items.owner_agent_id IN" in one
        assert "work_items.created_by_agent_id IN" in one
        assert "work_items.workspace_id IN" in one

    def test_no_partner_outside_a_partner_task(self) -> None:
        assert current_partner() is None
        partner = PartnerPrincipal(exposure_id=uuid.UUID(int=1), client_id="c")
        with partner_task_scope(principal=partner):
            assert current_partner() == partner
        assert current_partner() is None


ME = uuid.uuid4()
PARTNER = PartnerPrincipal(exposure_id=uuid.UUID(int=7), client_id="ctem-orchestrator")
FILING_RUNS = [uuid.UUID(int=9)]
LIMIT = (
    "Limited to the items this A2A partner's tasks filed: this run answers a partner task. "
    "Other items are not listed here; an empty list does not mean they do not exist."
)
PLAIN = {
    "all": "Scope all: every item your user can see.",
    "fleet": "Scope fleet: CEO Office, 1 member(s).",
    "own": "Scope own: items you own or created.",
}


class TestTheAnswerStatesThePartnerLimit:
    """#6486: a limited list never reads as every item the user can see."""

    @pytest.fixture(autouse=True)
    def _stores(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: list[dict[str, Any]] = []
        self.scopes: list[ColumnElement[bool] | None] = []
        self.home_fleet: uuid.UUID | None = None

        async def home(_agent_id: object) -> tuple[Any, ...]:
            return (uuid.UUID(int=1), "CEO Office", (ME,), uuid.UUID(int=2))

        async def is_admin(_user_id: object) -> bool:
            return True

        async def listed(**kwargs: Any) -> list[dict[str, Any]]:
            self.scopes.append(kwargs["scope"])
            return self.rows

        async def grouped(**kwargs: Any) -> list[tuple[str, int]]:
            self.scopes.append(kwargs["scope"])
            return [("open", len(self.rows))] if self.rows else []

        async def partner_fleet_id(_partner: PartnerPrincipal) -> uuid.UUID | None:
            return self.home_fleet

        async def filing_runs(_partner: PartnerPrincipal) -> list[uuid.UUID]:
            return FILING_RUNS

        monkeypatch.setattr(coordination_scope, "read_home_fleet", home)
        monkeypatch.setattr(coordination_scope, "user_is_admin", is_admin)
        monkeypatch.setattr(wi_service, "list_work_items", listed)
        monkeypatch.setattr(wi_service, "count_work_items_grouped", grouped)
        monkeypatch.setattr(partner_fleet, "partner_home_fleet_id", partner_fleet_id)
        monkeypatch.setattr(partner_runs, "partner_filing_run_ids", filing_runs)

    def _fill(self, shape: str) -> dict[str, Any]:
        if shape != "empty":
            self.rows = [
                {
                    "id": str(uuid.uuid4()),
                    "title": "x",
                    "status": "open",
                    "priority": "medium",
                    "is_stale": False,
                    "description": "",
                }
            ]
        return {"group_by": "status"} if shape == "grouped" else {}

    async def _first_line(self, **arguments: Any) -> str:
        _, executor = build_work_item_tools(AsyncSession(), str(uuid.uuid4()), str(ME))
        call = ToolCall(id="1", name="list_work_items", arguments=arguments)
        return str((await executor.execute_tool(call)).content).splitlines()[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shape", ["empty", "list", "grouped"])
    @pytest.mark.parametrize("scope", ["all", "fleet", "own"])
    async def test_inside_a_partner_task(self, scope: str, shape: str) -> None:
        arguments = self._fill(shape)
        with partner_task_scope(principal=PARTNER):
            line = await self._first_line(scope=scope, **arguments)
        kept = "Scope all." if scope == "all" else PLAIN[scope]
        assert line.endswith(f"{kept} {LIMIT}")
        assert "every item your user can see" not in line
        assert self.scopes[0] is not None
        assert _sql(partner_work_items_clause(PARTNER, FILING_RUNS)) in _sql(self.scopes[0])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("lookup", [{"correlation_key": "loop:1"}, {"correlation_key_prefix": "loop:"}])
    async def test_a_key_lookup_in_a_task_spawned_from_the_partner_task(self, lookup: dict[str, str]) -> None:
        """The worker reopens the scope from the queued payload, as the sub-agent adapter does."""
        with partner_task_scope(principal=PARTNER):
            payload = partner_scoped_payload({"task": "check the tickets"})
        assert current_partner() is None
        with partner_task_scope(queued_partner_task(payload), principal=queued_partner_principal(payload)):
            line = await self._first_line(scope="all", **lookup)
        assert line == f"No work items match those filters. Scope all. {LIMIT}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shape", ["empty", "list", "grouped"])
    async def test_the_home_fleet_is_named_when_the_exposure_lends_it(self, shape: str) -> None:
        arguments = self._fill(shape)
        self.home_fleet = uuid.UUID(int=1)
        with partner_task_scope(principal=PARTNER):
            line = await self._first_line(scope="all", **arguments)
        assert "tasks filed and the items of the exposed agent's home fleet (partner fleet reads are on)" in line

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shape", ["empty", "list", "grouped"])
    @pytest.mark.parametrize("scope", ["all", "fleet", "own"])
    async def test_the_wording_is_unchanged_outside_a_partner_task(self, scope: str, shape: str) -> None:
        arguments = self._fill(shape)
        line = await self._first_line(scope=scope, **arguments)
        assert line.endswith(PLAIN[scope])
        assert "partner" not in line
