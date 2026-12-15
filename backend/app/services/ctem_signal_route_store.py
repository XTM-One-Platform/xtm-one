# SPDX-License-Identifier: Apache-2.0

"""The stored signal routes of an organization (#4686, distribution S1c, slice 2).

``services/ctem_signal_routes`` is the pure model (:class:`~app.services.ctem_signal_routes.Route`,
``is_routed``); this module reads and writes the ``ctem_signal_routes`` rows:

- :func:`load_routes` answers the routes of one organization as :class:`Route` values;
- :func:`add_routes` writes routes a person added, each checked against the compatibility table
  (``PATH_SOURCES``) or naming a custom webhook source of that path, idempotent on the unique key;
- :func:`remove_routes` deletes routes; a route that does not exist is not an error.

No recording point reads the stored routes yet: they keep reading the exclusion lists of the
profile until the slice that writes the routes effective at upgrade and moves the recording
points onto ``is_routed``, so a write here changes no signal today. No model call.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from app.models.ctem_signal import TRIGGER_PATHS
from app.models.ctem_signal_route import (ALL_INTEGRATIONS, ROUTE_ORIGINS,
                                          CtemSignalRoute)
from app.services.ctem_signal_routes import Route, compatible
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

#: The source key prefix of a custom webhook source (``ctem_webhook_sources.source_key``).
WEBHOOK_KEY_PREFIX = "webhook:webhook:"
#: Routes one call may add or remove.
MAX_ROUTES_PER_CALL = 200


class RouteError(ValueError):
    """A route that cannot be written, with the reason in words."""


def _clean(route: Route) -> Route:
    integration = (route.integration_id or ALL_INTEGRATIONS).strip().lower()
    return Route(route.trigger_path.strip(), route.source_key.strip(), integration)


def check(route: Route, webhook_paths: dict[str, str]) -> None:
    """Refuse a route on an unknown path, or of a source that cannot feed it.

    *webhook_paths* maps each custom webhook source key to its path: a webhook source feeds only
    the path it was created for. Every other source must be listed for the path in ``PATH_SOURCES``.
    """
    if route.trigger_path not in TRIGGER_PATHS:
        raise RouteError(f"Unknown trigger path: {route.trigger_path}")
    if route.source_key.startswith(WEBHOOK_KEY_PREFIX):
        if webhook_paths.get(route.source_key) != route.trigger_path:
            raise RouteError(f"Webhook source {route.source_key} does not feed {route.trigger_path}")
        return
    if not compatible(route.trigger_path, route.source_key):
        raise RouteError(f"Source {route.source_key} cannot feed {route.trigger_path}")
    if len(route.integration_id) > 64:
        raise RouteError("Integration id too long")


async def webhook_paths(db: AsyncSession) -> dict[str, str]:
    """Each custom webhook source key with the path it feeds."""
    from app.models.ctem_webhook_source import CtemWebhookSource
    from app.services.ctem_webhook_sources import source_key

    rows = (await db.execute(select(CtemWebhookSource.id, CtemWebhookSource.trigger_path))).all()
    return {source_key(r[0]): r[1] for r in rows}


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


async def list_rows(db: AsyncSession, organization_id: uuid.UUID) -> list[dict[str, Any]]:
    """The stored routes of *organization_id* with who wrote them and when, path then source order."""
    rows = (
        (
            await db.execute(
                select(CtemSignalRoute)
                .where(CtemSignalRoute.organization_id == organization_id)
                .order_by(CtemSignalRoute.trigger_path, CtemSignalRoute.source_key, CtemSignalRoute.integration_id)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "trigger_path": r.trigger_path,
            "source_key": r.source_key,
            "integration_id": r.integration_id or ALL_INTEGRATIONS,
            "origin": r.origin,
            "created_by": r.created_by,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


async def add_routes(
    db: AsyncSession,
    organization_id: uuid.UUID,
    routes: Iterable[Route],
    *,
    origin: str = "person",
    created_by: str | None = None,
) -> list[Route]:
    """Write *routes* (the caller commits); answers the routes newly written, an existing one skipped.

    Every route is checked first (:func:`check`): one refused route writes nothing.
    """
    if origin not in ROUTE_ORIGINS:
        raise RouteError(f"origin must be one of {', '.join(ROUTE_ORIGINS)}")
    wanted = sorted({_clean(r) for r in routes})
    if len(wanted) > MAX_ROUTES_PER_CALL:
        raise RouteError(f"At most {MAX_ROUTES_PER_CALL} routes per call")
    hooks = await webhook_paths(db) if any(r.source_key.startswith(WEBHOOK_KEY_PREFIX) for r in wanted) else {}
    for r in wanted:
        check(r, hooks)
    added: list[Route] = []
    for r in wanted:
        inserted = (
            await db.execute(
                pg_insert(CtemSignalRoute)
                .values(
                    id=uuid.uuid4(),
                    organization_id=organization_id,
                    trigger_path=r.trigger_path,
                    source_key=r.source_key,
                    integration_id=r.integration_id,
                    origin=origin,
                    created_by=created_by,
                )
                .on_conflict_do_nothing(constraint="uq_ctem_signal_routes_path_source_integration")
                .returning(CtemSignalRoute.id)
            )
        ).first()
        if inserted is not None:
            added.append(r)
    if added:
        _forget_maps()
    return added


async def remove_routes(db: AsyncSession, organization_id: uuid.UUID, routes: Iterable[Route]) -> int:
    """Delete *routes* of *organization_id* (the caller commits); answers how many rows went."""
    wanted = sorted({_clean(r) for r in routes})
    if not wanted:
        return 0
    if len(wanted) > MAX_ROUTES_PER_CALL:
        raise RouteError(f"At most {MAX_ROUTES_PER_CALL} routes per call")
    clause = or_(
        *(
            and_(
                CtemSignalRoute.trigger_path == r.trigger_path,
                CtemSignalRoute.source_key == r.source_key,
                CtemSignalRoute.integration_id == r.integration_id,
            )
            for r in wanted
        )
    )
    result: Any = await db.execute(
        delete(CtemSignalRoute).where(CtemSignalRoute.organization_id == organization_id, clause)
    )
    _forget_maps()
    return int(result.rowcount or 0)


def _forget_maps() -> None:
    """A route written: the recorders' cached exclusion maps of this pod are read again (#4686 slice 2b-ii)."""
    from app.services.ctem_signal_sources import forget_exclusions

    forget_exclusions()


__all__ = [
    "MAX_ROUTES_PER_CALL",
    "WEBHOOK_KEY_PREFIX",
    "RouteError",
    "add_routes",
    "check",
    "list_rows",
    "load_routes",
    "remove_routes",
    "webhook_paths",
]
