# SPDX-License-Identifier: Apache-2.0

"""Write the signal sources and routes in effect today, once, at upgrade (#4686, S1c slice 2b).

Slices 1 and 2a' added the explicit routes (``ctem_signal_routes``) and the added sources
(``ctem_added_sources``) with no row written. This module writes, once per organization, the rows
that say what records today, so the slice that moves the recording points onto
:func:`~app.services.ctem_signal_routes.is_routed` stops nothing:

- the routes are :func:`~app.services.ctem_signal_routes.routes_from_profile` of the primary
  organization's current profile with the platform's connected integrations (the OAuth default app
  of a provider counted as one of its integrations), plus one route per custom webhook source to the
  path it was created for;
- the added sources are exactly the integrations those routes name: a route of every integration adds
  each connected integration of its provider (and its OAuth default app), a route of one integration
  adds that one, a provider that needs no integration is added once;
- an integration whose intake switch is off (``exposure_intake``, #4642), or a webhook source switched
  off, is added paused: it feeds nothing today, and its routes are kept for the day it is resumed.

:func:`plan` is pure; :func:`write_upgrade` writes one organization (the caller commits) and skips an
organization that already holds an added source or a route, so a person's choices are never
overwritten; :func:`run_upgrade_repair` runs it for the primary organization once, under an advisory
lock, from the worker's upgrade repairs (``ctem_upgrade_repairs``). Still no recording point reads the
rows: this slice changes no signal. No model call.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.core.utils import format_exception_message
from app.models.ctem_signal_route import ALL_INTEGRATIONS
from app.services.ctem_added_sources import (MAX_SOURCES_PER_CALL,
                                             WEBHOOK_PROVIDER, SourceRef)
from app.services.ctem_signal_route_store import MAX_ROUTES_PER_CALL
from app.services.ctem_signal_routes import (NO_INTEGRATION_PROVIDERS, Route,
                                             routes_from_profile)
from app.services.ctem_signal_sources import (OAUTH_DEFAULT_INTEGRATION,
                                              PATH_SOURCES)
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The rows this upgrade writes are recorded as written by the migration, not by a person.
ORIGIN = "migration"
_UPGRADE_LOCK_KEY = "ctem-signal-routes-upgrade"


@dataclass(frozen=True)
class WebhookSource:
    """A custom webhook source: its id, the path it feeds and its switch."""

    id: str
    trigger_path: str
    enabled: bool


@dataclass
class UpgradePlan:
    """What the upgrade writes for one organization."""

    routes: set[Route] = field(default_factory=set)
    #: Each added source with its paused flag.
    sources: dict[SourceRef, bool] = field(default_factory=dict)


def _source_provider(key: str) -> str:
    return key.split(":", 1)[0]


def plan(
    profile: Any,
    connected: Mapping[str, Iterable[str]],
    *,
    intake_off: Iterable[str] = (),
    webhooks: Iterable[WebhookSource] = (),
) -> UpgradePlan:
    """The routes and added sources that record what the profile records today. Pure.

    *connected* maps each provider to its connected integration ids (the OAuth default app as
    :data:`OAUTH_DEFAULT_INTEGRATION`); *intake_off* holds the integration ids whose intake switch is off.
    """
    ids = {provider: {str(i).lower() for i in values} for provider, values in connected.items()}
    off = {str(i).lower() for i in intake_off}
    out = UpgradePlan(routes=routes_from_profile(profile, ids))
    for route in out.routes:
        provider = _source_provider(route.source_key)
        if provider in NO_INTEGRATION_PROVIDERS:
            out.sources[SourceRef(provider)] = False
            continue
        named = ids.get(provider, set()) if route.integration_id == ALL_INTEGRATIONS else {route.integration_id}
        for iid in named:
            out.sources[SourceRef(provider, iid)] = iid in off
    for hook in webhooks:
        hook_id = str(hook.id).lower()
        out.routes.add(Route(hook.trigger_path, f"{WEBHOOK_PROVIDER}:{WEBHOOK_PROVIDER}:{hook_id}"))
        out.sources[SourceRef(WEBHOOK_PROVIDER, hook_id)] = not hook.enabled
    return out


async def _connected(db: AsyncSession) -> dict[str, set[str]]:
    """The platform's connected integration ids per signal provider, OAuth default apps included."""
    from app.models.oauth_default import OAuthDefault
    from app.services.ctem_signal_sources import platform_connected_ids

    providers = tuple(sorted({s.provider for row in PATH_SOURCES.values() for s in row}))
    out = {p: {str(i).lower() for i in v} for p, v in (await platform_connected_ids(db, providers)).items()}
    defaults = (await db.execute(select(OAuthDefault.provider).where(OAuthDefault.provider.in_(providers)))).scalars()
    for provider in defaults:
        out.setdefault(provider, set()).add(OAUTH_DEFAULT_INTEGRATION)
    return out


async def _intake_off(db: AsyncSession) -> set[str]:
    from app.models.exposure_finding import ExposureIntake

    rows = (await db.execute(select(ExposureIntake.integration_id).where(ExposureIntake.enabled.is_(False)))).scalars()
    return {str(i).lower() for i in rows}


async def _webhooks(db: AsyncSession) -> list[WebhookSource]:
    from app.models.ctem_webhook_source import CtemWebhookSource

    rows = (
        await db.execute(select(CtemWebhookSource.id, CtemWebhookSource.trigger_path, CtemWebhookSource.enabled))
    ).all()
    return [WebhookSource(str(r[0]), r[1], bool(r[2])) for r in rows]


async def already_written(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether *organization_id* holds an added source or a route: a person or an earlier upgrade chose."""
    from app.models.ctem_added_source import CtemAddedSource
    from app.models.ctem_signal_route import CtemSignalRoute

    for model in (CtemAddedSource, CtemSignalRoute):
        found = (
            await db.execute(select(func.count()).select_from(model).where(model.organization_id == organization_id))
        ).scalar_one()
        if found:
            return True
    return False


def _chunks[T](items: list[T], size: int) -> Iterable[list[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def write_upgrade(db: AsyncSession, organization_id: uuid.UUID, profile: Any) -> dict[str, int]:
    """Write the plan of *organization_id* (the caller commits); nothing when it already holds rows.

    Answers the counts: ``sources``, ``paused`` and ``routes`` written, ``skipped`` 1 when the
    organization already held an added source or a route.
    """
    from app.services import ctem_added_sources as added
    from app.services import ctem_signal_route_store as store

    if await already_written(db, organization_id):
        return {"sources": 0, "paused": 0, "routes": 0, "skipped": 1}
    wanted = plan(profile, await _connected(db), intake_off=await _intake_off(db), webhooks=await _webhooks(db))
    refs = sorted(wanted.sources)
    written: list[SourceRef] = []
    for chunk in _chunks(refs, MAX_SOURCES_PER_CALL):
        written += await added.add_sources(db, organization_id, chunk, origin=ORIGIN)
    paused = [r for r in refs if wanted.sources[r]]
    for chunk in _chunks(paused, MAX_SOURCES_PER_CALL):
        await added.set_paused(db, organization_id, chunk, True)
    routes: list[Route] = []
    for batch in _chunks(sorted(wanted.routes), MAX_ROUTES_PER_CALL):
        routes += await store.add_routes(db, organization_id, batch, origin=ORIGIN)
    return {"sources": len(written), "paused": len(paused), "routes": len(routes), "skipped": 0}


async def run_upgrade_repair() -> dict[str, int]:
    """Write the sources and routes of the primary organization once, at upgrade. Never raises.

    One replica at a time (a session advisory lock). The rows themselves are the marker: an
    organization that holds one is skipped, so a rerun writes nothing and a person's later choice
    (a source removed, a route added) is never overwritten.
    """
    from app.core.database import async_session
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    out: dict[str, int] = {"sources": 0, "paused": 0, "routes": 0, "skipped": 0}
    try:
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return out
            try:
                async with async_session() as db:
                    primary = await get_primary(db)
                    if primary is None:
                        return out
                    version = await org_context.current_version(db, primary.id)
                    profile = await org_context.settings_profile(db, version)
                    out = await write_upgrade(db, primary.id, profile)
                    await db.commit()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4686 signal sources and routes at upgrade: %s", out)
    except Exception as exc:
        logger.error("CTEM signal sources and routes at upgrade not written: %s", format_exception_message(exc))
    return out


__all__ = [
    "ORIGIN",
    "UpgradePlan",
    "WebhookSource",
    "already_written",
    "plan",
    "run_upgrade_repair",
    "write_upgrade",
]
