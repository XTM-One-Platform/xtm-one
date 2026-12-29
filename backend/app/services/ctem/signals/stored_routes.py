# SPDX-License-Identifier: Apache-2.0

"""The added sources and the routes of an organization, as stored (#4686)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_added_source import CtemAddedSource
from app.models.ctem_signal_route import ALL_INTEGRATIONS, CtemSignalRoute


@dataclass(frozen=True, order=True)
class SourceRef:
    """One added source: *integration_id* of *provider* (``""`` for a provider that needs none)."""

    provider: str
    integration_id: str = ""


async def load_sources(db: AsyncSession, organization_id: uuid.UUID) -> dict[SourceRef, bool]:
    """Every added source of *organization_id* with its paused flag."""
    rows = (
        await db.execute(
            select(CtemAddedSource.provider, CtemAddedSource.integration_id, CtemAddedSource.paused).where(
                CtemAddedSource.organization_id == organization_id
            )
        )
    ).all()
    return {SourceRef(r[0], r[1] or ""): bool(r[2]) for r in rows}


@dataclass(frozen=True, order=True)
class Route:
    """One route: *source_key* feeds *trigger_path* for *integration_id* (``""``: every integration)."""

    trigger_path: str
    source_key: str
    integration_id: str = ALL_INTEGRATIONS


async def load_routes(db: AsyncSession, organization_id: uuid.UUID) -> set[Route]:
    """The routes stored for *organization_id*."""
    rows = (
        await db.execute(
            select(CtemSignalRoute.trigger_path, CtemSignalRoute.source_key, CtemSignalRoute.integration_id).where(
                CtemSignalRoute.organization_id == organization_id
            )
        )
    ).all()
    return {Route(r[0], r[1], r[2] or ALL_INTEGRATIONS) for r in rows}
