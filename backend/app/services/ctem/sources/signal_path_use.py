# SPDX-License-Identifier: Apache-2.0

"""Use a source on one trigger path, or take it off: the one write behind "Use on this path" (#6987).

What feeds a path is answered by the organization's routes and added sources once it holds any
(``ctem_signal_sources.routed_maps``, #4686), and by the profile's lists (``signal_sources.excluded``,
``included``) until then. :func:`set_source_use` writes the one in force, so the switch always changes
what the recording points read:

- routes in force: off removes every route of the source on the path; on writes its routes and clears an
  exclusion the profile still holds, which :func:`~app.services.ctem.signals.signal_sources.routed_maps` adds to
  what the routes leave out;
- no route and no added source yet: the profile's lists.

The answer is the state read back after the write, never the state asked for. No model call.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal_route import ALL_INTEGRATIONS
from app.services.ctem.signals import stored_routes
from app.services.ctem.signals.route_maps import NO_INTEGRATION_PROVIDERS
from app.services.ctem.signals.signal_sources import connected_integration_ids, excluded_for
from app.services.ctem.signals.source_paths import PATH_SOURCES, key_tuple
from app.services.ctem.signals.stored_routes import Route, SourceRef
from app.services.ctem.sources import added_sources
from app.services.ctem.sources import signal_route_store as store
from app.services.ctem.sources.signal_routes import compatible


class SourceUseError(ValueError):
    """A source that cannot be used on, or taken off, a path, with the reason in words."""


@dataclass
class SourceUse:
    """What :func:`set_source_use` wrote, and whether the source is used on the path as read back."""

    used: bool
    added_routes: list[Route] = field(default_factory=list)
    removed_routes: list[Route] = field(default_factory=list)
    added_sources: list[SourceRef] = field(default_factory=list)


def with_path_use(settings: dict[str, Any], path: str, key: str, use: bool, *, default_on: bool) -> dict[str, Any]:
    """The profile's ``signal_sources`` with *key* used on *path* or not, every other list kept. Pure.

    A source on by default goes through ``excluded``; one off by default goes through ``included`` and
    is never left in ``excluded``.
    """

    def listed(lists: dict[str, list[str]] | None, on: bool) -> dict[str, list[str]]:
        out = {p: list(keys) for p, keys in (lists or {}).items()}
        keys = {k for k in out.pop(path, []) if k != key} | ({key} if on else set())
        return {**out, path: sorted(keys)} if keys else out

    out = {**settings, "excluded": listed(settings.get("excluded"), default_on and not use)}
    if not default_on:
        out["included"] = listed(settings.get("included"), use)
    return out


async def _in_force(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether the routes and added sources answer what feeds a path (the rule of ``routed_maps``)."""
    return bool(
        await stored_routes.load_routes(db, organization_id) or await stored_routes.load_sources(db, organization_id)
    )


async def _route_on(
    db: AsyncSession, organization_id: uuid.UUID, path: str, key: str, provider: str, created_by: str
) -> tuple[list[SourceRef], list[Route]]:
    """Route *key* to *path*: the sources and the routes newly written.

    The integration map is per source key (``maps_from_routes``): an integration this path named would
    also feed the source's other paths. So a source routed elsewhere takes the same integrations here,
    and one routed nowhere takes each added integration of its provider. A provider with none added yet
    gets its connected integrations added first: a route alone would record nothing.
    """
    routed = {r.integration_id for r in await stored_routes.load_routes(db, organization_id) if r.source_key == key}
    refs = [r for r in await stored_routes.load_sources(db, organization_id) if r.provider == provider]
    new_refs: list[SourceRef] = []
    if not refs:
        if provider in NO_INTEGRATION_PROVIDERS:
            refs = [SourceRef(provider)]
        else:
            ids = (await connected_integration_ids(db, (provider,))).get(provider, set())
            refs = [SourceRef(provider, i) for i in sorted(ids)]
        if not refs:
            raise SourceUseError("No integration of this source is connected")
        new_refs = await added_sources.add_sources(db, organization_id, refs, created_by=created_by)
    wanted = {ALL_INTEGRATIONS} if ALL_INTEGRATIONS in routed else routed or {r.integration_id for r in refs}
    routes = [Route(path, key, i) for i in wanted]
    return new_refs, await store.add_routes(db, organization_id, routes, created_by=created_by)


async def set_source_use(
    db: AsyncSession, organization_id: uuid.UUID, path: str, key: str, use: bool, *, author_user_id: uuid.UUID
) -> SourceUse:
    """Use the source *key* on *path*, or take it off (the caller commits); answers the state read back.

    Raises :class:`SourceUseError` for a source that cannot feed the path, or that no connected
    integration can feed; ``StaleRevisionError`` when the profile was saved at the same time.
    """
    from app.services.organization import profile as org_context

    if not compatible(path, key):
        raise SourceUseError(f"Source {key} cannot feed {path}")
    source = next(s for s in PATH_SOURCES[path] if s.key == key)
    result = SourceUse(used=use)
    if await _in_force(db, organization_id):
        if use:
            result.added_sources, result.added_routes = await _route_on(
                db, organization_id, path, key, source.provider, str(author_user_id)
            )
        else:
            stored = await stored_routes.load_routes(db, organization_id)
            result.removed_routes = sorted(r for r in stored if r.trigger_path == path and r.source_key == key)
            await store.remove_routes(db, organization_id, result.removed_routes)
    # Read again: with its last route gone and no source added, the organization is back on the profile's lists.
    in_force = await _in_force(db, organization_id)

    current = await org_context.current_version(db, organization_id)
    values = org_context.parse_profile(org_context.profile_json(current)).model_dump(mode="json")
    before = dict(values.get("signal_sources") or {})
    if in_force:
        # The routes hold the choice: an exclusion left in the profile would keep a routed source off.
        after = {**before, "excluded": with_path_use(before, path, key, True, default_on=True)["excluded"]}
    else:
        after = with_path_use(before, path, key, use, default_on=source.default_on)
    if after != before:
        await org_context.save_version(
            db,
            org_context.parse_profile({**values, "signal_sources": after}),
            source="form",
            author_user_id=author_user_id,
            organization_id=organization_id,
            expected_revision=current.revision if current is not None else None,
            audit_summary=f"signal source {key} {'used on' if use else 'taken off'} {path}",
        )
    profile = await org_context.settings_profile(db, await org_context.current_version(db, organization_id))
    excluded = await excluded_for(db, organization_id, profile)
    result.used = key_tuple(key) not in excluded.get(path, set())
    return result


__all__ = ["SourceUse", "SourceUseError", "set_source_use", "with_path_use"]
