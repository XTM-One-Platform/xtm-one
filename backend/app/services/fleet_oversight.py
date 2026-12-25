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

"""An administrator's oversight of the coordination of every fleet.

A work item or a shared-state entry a personal fleet writes outside a workspace
carries its owner's ``user_id``: only that person read it, so an administrator
lost sight of a fleet the day it changed owner, while its agents, runs, traces
and costs stayed open to them (``dev-docs/ADRs/administrator-oversight.md``).

* **What:** the rows of a FLEET: an unfiled row one of its home members owns
  (a work item: or created, or claimed), and a row filed in its workspace while
  that workspace is live. A row of no fleet stays private to its owner.
* **Who reads:** an administrator on the REST API, and an agent whose turn or
  run acts for one, unless strict admin access for agent tools or a Platform
  Health turn keeps agents to the person's own tiers.
* **Who writes:** an administrator on the REST API alone, never an agent; each
  write on another person's row is recorded in the audit log.
* **Never implicit:** a caller opts in. The duplicate checks and the key lookup
  of a write keep the person's own tiers, so nobody's new item folds onto, and
  nobody's key resolves to, another person's row.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, and_, or_, select

from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.company_managed_writes import CompanyManagedWriter

logger = logging.getLogger(__name__)


def agent_oversees_fleets(reader: CompanyManagedWriter | None) -> bool:
    """Whether *reader* is an agent that reads every fleet for the administrator it acts for."""
    if reader is None or reader.agent_id is None or not reader.acting_admin:
        return False
    from app.core.security_options import security_option
    from app.services.health.identity import in_health_reach

    return not in_health_reach() and not security_option("agent_tools_strict_admin_access")


def _of_a_fleet(workspace_column: Any, *agent_columns: Any) -> ColumnElement[bool]:
    from app.models.workspace import Workspace

    homes = select(FleetMember.agent_id).where(
        FleetMember.role == FLEET_ROLE_MEMBER,
        FleetMember.agent_id.is_not(None),
    )
    hosted = (
        select(Fleet.workspace_id)
        .join(Workspace, Workspace.id == Fleet.workspace_id)
        .where(Workspace.is_archived.is_(False))
    )
    return or_(
        and_(workspace_column.is_(None), or_(*(column.in_(homes) for column in agent_columns))),
        workspace_column.in_(hosted),
    )


def fleet_items_clause() -> ColumnElement[bool]:
    """The work items that belong to a fleet, whoever owns it."""
    from app.models.work_item import WorkItem

    return _of_a_fleet(
        WorkItem.workspace_id, WorkItem.owner_agent_id, WorkItem.created_by_agent_id, WorkItem.claimed_by_agent_id
    )


def fleet_states_clause() -> ColumnElement[bool]:
    """The shared-state entries that belong to a fleet, whoever owns it."""
    from app.models.shared_state import SharedState

    return _of_a_fleet(SharedState.workspace_id, SharedState.owner_agent_id)


async def audit_oversight_write(
    db: AsyncSession,
    writer: CompanyManagedWriter,
    *,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    entity_name: str,
    owner_id: uuid.UUID | None,
    summary: str,
) -> None:
    """One audit row, in the write's own transaction, when an administrator changes another person's row."""
    if writer.administrator_id is None or owner_id is None or owner_id == writer.administrator_id:
        return
    from app.models.user import User
    from app.services.audit import log_audit

    administrator = await db.get(User, writer.administrator_id)
    if administrator is None:
        logger.warning("No user behind the administrator's %s of %s %s", action, entity_type, entity_id)
        return
    await log_audit(
        db,
        user=administrator,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        entity_name=entity_name[:255],
        summary=summary[:1000],
        details={"tier": "administrator", "owner_user_id": str(owner_id)},
    )


__all__ = ["agent_oversees_fleets", "audit_oversight_write", "fleet_items_clause", "fleet_states_clause"]
