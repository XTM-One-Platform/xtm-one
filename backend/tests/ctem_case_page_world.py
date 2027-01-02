# SPDX-License-Identifier: Apache-2.0

"""A case with what a running platform holds around it (#6303): the shape of the opens of ctem.one.

The seeded cases of #7400 sent 36 statements on a repeat open where production sent 83: they had no organization
profile, no ticket behaviour, no fleet, no gate, no decision and a history written by ``system`` alone.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.builtin_agents import CTEM_CASE_ASSIGNMENT_NAME, CTEM_LOOP_CASE_FLEET
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.decision import Decision
from app.models.domain_settings import CasesSettings, ExposurePolicySettings, SignalsSettings
from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember
from app.models.group import Group, GroupMember
from app.models.inventory_primary_assets import InventoryPrimaryAsset, InventoryPrimaryAssetRecord
from app.models.organization_asset_record import (
    OrganizationAssetGroup,
    OrganizationAssetGroupMember,
    OrganizationAssetRecord,
)
from app.models.organization_pir import OrganizationPir
from app.models.organization_profile import OrganizationProfileRecord
from app.models.role import GroupRole, Role
from app.models.ticket_behaviors import TicketBehavior
from app.models.user import User
from app.models.work_item import WorkItem
from app.models.workspace import Workspace
from app.services.capabilities import CTEM_CASES_DECIDE
from app.services.ctem.cases import case_routing, relevance_record
from app.services.ctem.scoping import case_relevance, loop_requests

PIR_ID = "0a6303aa-0000-4000-8000-000000006303"
SAMPLE_GROUP = "openaev-group-windows"


def fixed_id(name: str) -> uuid.UUID:
    """The same id on every run, so two dumps of the page compare field by field."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"6303:{name}")


async def like_production(session: AsyncSession, world: dict[str, Any], at: datetime) -> dict[str, Any]:
    """Add to *world* (a seeded case) the configuration, the history and the cards production holds; commits.

    *world* gains ``viewer``: a person whose group reads and decides cases, and who reads no company decision
    filed for the administrator alone.
    """
    org, admin, case_id = world["org"], world["admin"], world["case"]
    viewer = User(
        id=fixed_id("viewer"), email="viewer@test.local", full_name="Vic Viewer", hashed_password="x", role="user"
    )
    team = Group(id=fixed_id("team"), name="Endpoint team")
    role = Role(id=fixed_id("role"), name="Case deciders", capabilities=[CTEM_CASES_DECIDE])
    workspace = Workspace(id=fixed_id("workspace"), name="CTEM", slug="ctem", is_company_managed=True)
    agents = [
        Agent(id=fixed_id("analyst"), name="Scoping analyst", is_company_managed=True),
        Agent(id=fixed_id("private"), name="Private agent", user_id=admin),
    ]
    session.add_all([viewer, team, role, workspace, *agents])
    await session.flush()
    fleet = Fleet(
        id=fixed_id("fleet"),
        workspace_id=workspace.id,
        name="CTEM loop",
        slug=CTEM_LOOP_CASE_FLEET,
        is_builtin=True,
        is_company_managed=True,
        case_ownership={"paths": None, "key": "ctem:f1"},
    )
    session.add_all(
        [
            GroupMember(group_id=team.id, user_id=viewer.id),
            GroupRole(group_id=team.id, role_id=role.id),
            fleet,
            OrganizationProfileRecord(organization_id=org, profile={}),
            TicketBehavior(organization_id=org, is_default=True, slug="", integration="jira-1", project="OPS", sync={}),
            SignalsSettings(organization_id=org, settings={"owned_domains": ["corp.example"]}),
            CasesSettings(organization_id=org, settings={"case_decision_fallback": f"group:{team.id}"}),
            ExposurePolicySettings(
                organization_id=org,
                settings={
                    "validation_sample_groups": [
                        {"platform": "Windows", "asset_group_id": SAMPLE_GROUP, "name": "Windows sample"}
                    ]
                },
            ),
            OrganizationPir(pir_id=PIR_ID, name="Ransomware on endpoints", question="Who targets us?", min_score=60),
        ]
    )
    asset = InventoryPrimaryAsset(
        id=fixed_id("primary"), organization_id=org, name="Payroll", name_key="payroll", position=1
    )
    session.add(asset)
    await session.flush()
    session.add(InventoryPrimaryAssetRecord(organization_id=org, primary_asset_id=asset.id, fields={"name": "Payroll"}))
    session.add(FleetMember(fleet_id=fleet.id, agent_id=agents[0].id, role=FLEET_ROLE_MEMBER))
    for name, event in (
        (CTEM_CASE_ASSIGNMENT_NAME, "ctem_case.opened"),
        ("Case check requested", loop_requests.CASE_CHECK_REQUESTED),
    ):
        session.add(
            Assignment(
                agent_id=agents[0].id,
                name=name,
                trigger_type="platform_event",
                trigger_config={"event": event},
                prompt="Work the case.",
                enabled=True,
            )
        )
    groups = [
        OrganizationAssetGroup(
            id=fixed_id(f"sample-{n}"),
            organization_id=org,
            source="openaev",
            external_id=SAMPLE_GROUP if n == 0 else f"other-{n}",
            name="Windows sample" if n == 0 else f"Other {n}",
            name_key="windows sample" if n == 0 else f"other {n}",
        )
        for n in range(3)
    ]
    records = [
        OrganizationAssetRecord(
            id=fixed_id(f"record-{n}"),
            organization_id=org,
            source="openaev",
            external_id=f"endpoint-{n}",
            name=f"sample-{n}",
            name_key=f"sample-{n}",
            fields={"os_family": "Windows", "status": "inactive" if n == 2 else "active"},
        )
        for n in range(3)
    ]
    session.add_all([*groups, *records])
    await session.flush()
    for group in groups:
        session.add_all([OrganizationAssetGroupMember(group_id=group.id, record_id=r.id) for r in records])

    case = await session.get(CtemCase, case_id)
    assert case is not None
    case.keys = [*(case.keys or []), "fix:contoso-agent-2.0"]
    analyst = str(agents[0].id)
    relevance = relevance_record.relevance_record({"score": 72, "bar": 50, "pir_id": PIR_ID})
    gate, other = fixed_id("gate-item"), fixed_id("other-item")

    def happened(minutes: int, **fields: Any) -> CtemCaseEvent:
        return CtemCaseEvent(
            id=fixed_id(f"event-{minutes}"), case_id=case_id, at=at - timedelta(minutes=minutes), **fields
        )

    session.add_all(
        [
            happened(60, actor="system", kind="opened"),
            happened(50, actor=str(agents[1].id), kind="note", reason="Read by a private agent."),
            happened(40, actor=analyst, kind="note", reason="Verdict scoping: proven affected."),
            CtemCaseEvent(
                id=fixed_id("relevance"),
                case_id=case_id,
                at=at - timedelta(minutes=40),
                actor=analyst,
                kind=case_relevance.RELEVANCE_KIND,
                evidence=json.dumps(relevance),
            ),
            # Asked a moment ago: out of the catch-up backlog, so the page reads whether its asks are spent.
            happened(5, actor="system", kind=case_routing.OWNER_REQUESTED, to_value=CTEM_LOOP_CASE_FLEET),
            happened(30, actor=str(admin), kind="owner", from_value=f"group:{team.id}", to_value=str(admin)),
            happened(
                20,
                actor=analyst,
                kind="gate",
                from_value="ctem.analyst_review",
                to_value="waited",
                work_item_id=str(gate),
            ),
        ]
    )

    def item(ident: uuid.UUID, key: str, minutes: int, **fields: Any) -> WorkItem:
        return WorkItem(
            id=ident,
            title=key.split(":")[1],
            correlation_key=key,
            created_by_agent_id=agents[0].id,
            workspace_id=workspace.id,
            needs_human=True,
            status="blocked",
            created_at=at - timedelta(minutes=minutes),
            **fields,
        )

    cards = [
        item(gate, f"ctem:review:{case_id}", 20, is_company_managed=True),
        item(
            fixed_id("gap"),
            f"openaev:detection-desk:gap:{case_id}:host:T1059:no-rule",
            15,
            is_company_managed=True,
            payload={"ctem_case_id": str(case_id)},
        ),
        item(
            fixed_id("rule"),
            "ctem:production-change:rule:42",
            14,
            is_company_managed=True,
            payload={"changes": [{"case_id": str(case_id)}]},
        ),
    ]
    # Filed for the administrator alone: another viewer of the case never reads it.
    private = item(other, f"ctem:evidence:{case_id}", 10, user_id=admin)
    private.workspace_id = None
    session.add_all([*cards, private])
    await session.flush()
    for ident, recipient in ((gate, f"group:{team.id}"), (other, f"user:{admin}")):
        found = (await session.execute(Decision.__table__.select().where(Decision.source_id == ident))).first()
        if found is None:
            session.add(
                Decision(
                    source_type="work_item",
                    source_id=ident,
                    kind="approval",
                    recipient=recipient,
                    ask={"question": "Go?", "options": [{"key": "a", "label": "Go"}]},
                    created_at=at,
                    updated_at=at,
                )
            )
    await session.commit()
    return {**world, "viewer": viewer.id, "team": team.id}
