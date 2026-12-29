# SPDX-License-Identifier: Apache-2.0

"""Cleaning the ticket labels of a case."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services import platform_builds
from app.services.ctem.core import case_tickets
from app.services.ctem.ticketing import label_cleanup
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing.ticket_contract import KeepsLabels


async def clean_case(
    db: AsyncSession,
    case: CtemCase,
    behaviors: Any,
    adapters: dict[tuple[str, str], Any],
    cleanup: label_cleanup.LabelCleanup,
    *,
    now: datetime,
    deadline: float | None = None,
) -> None:
    """Look at the tickets of *case* within what the pass may still do. Commits; nothing is left uncommitted."""
    for ticket in label_cleanup.tickets_to_check(case, now):
        if cleanup.left <= 0 or cleanup.alone is False:
            return
        adapter = await _adapter_of(db, behaviors, ticket, adapters)
        if not isinstance(adapter, KeepsLabels):
            continue
        if deadline is not None and tk._monotonic() >= deadline:
            return
        if cleanup.alone is None:
            cleanup.alone = await platform_builds.runs_alone(db)
            if not cleanup.alone:
                return
        cleanup.left -= 1
        cleanup.done += int(await label_cleanup._clean(db, case, ticket, adapter, behaviors, cleanup, now))


async def _adapter_of(db: AsyncSession, behaviors: Any, ticket: dict[str, Any], adapters: dict[Any, Any]) -> Any:
    """The adapter that reaches *ticket*: its behaviour's, else another behaviour's on the same integration."""
    integration = str(ticket.get("integration") or "")
    behavior = behaviors.by_id(case_tickets.ticket_target(ticket))
    if behavior is None or behavior.integration.strip() != integration:
        behavior = behaviors.by_integration(integration)
    if behavior is None:
        return None
    return await tk._part_adapter(db, behavior, tk.parse_ticket_repository(str(ticket["key"])), adapters)
