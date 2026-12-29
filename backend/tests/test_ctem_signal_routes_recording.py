# SPDX-License-Identifier: Apache-2.0

"""#4686 slice 2b-ii: the recording points follow the routes and added sources once they are written.

* parity: the maps answered from the routes the upgrade writes equal the profile's maps for every
  source a connected provider can feed, so the upgrade changes no signal;
* a source with no route on a path is off there; an integration not added, paused, or named by no
  route of its source feeds nothing for it;
* until the upgrade writes a row, the profile's lists stay in force; the old panel's off switches
  stay off after it (union), until slice 3 deletes the panel.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.integration import Integration
from app.models.organization import Organization
from app.services.ctem.repairs import signal_routes_upgrade as upgrade
from app.services.ctem.signals import routed_maps, source_paths
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals.route_maps import NO_INTEGRATION_PROVIDERS
from app.services.ctem.signals.stored_routes import Route, SourceRef
from app.services.ctem.sources import added_sources as added
from app.services.ctem.sources import signal_route_store as store
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database

_A = "11111111-1111-4111-8111-111111111111"
_B = "22222222-2222-4222-8222-222222222222"


def _provider_path_key() -> tuple[str, str, str]:
    for path, row in source_paths.PATH_SOURCES.items():
        for s in row:
            if s.default_on and s.provider not in NO_INTEGRATION_PROVIDERS:
                return s.provider, path, s.key
    raise AssertionError("no default-on source needs an integration")


def _connected() -> dict[str, set[str]]:
    providers = {s.provider for row in source_paths.PATH_SOURCES.values() for s in row}
    return {p: {_A, _B} for p in providers if p not in NO_INTEGRATION_PROVIDERS}


def _flags(plan: upgrade.UpgradePlan) -> dict[tuple[str, str], bool]:
    return {(r.provider, r.integration_id): paused for r, paused in plan.sources.items()}


def _parity(profile: object, connected: dict[str, set[str]]) -> None:
    plan = upgrade.plan(profile, connected)
    excluded, taken_off = routed_maps.maps_from_routes(plan.routes, _flags(plan), connected)
    want_excluded = sources.parse_excluded(profile)
    want_off = sources.parse_excluded_integrations(profile)
    for path, row in source_paths.PATH_SOURCES.items():
        for s in row:
            if s.provider not in NO_INTEGRATION_PROVIDERS and not connected.get(s.provider):
                continue  # no integration: nothing records today, whatever the maps say
            ids = connected.get(s.provider) or {""}
            for iid in ids:
                kind = s.key.split(":")[1]
                name = s.key.split(":", 2)[2] if s.key.count(":") > 1 else ""
                today = not sources.is_excluded(want_excluded, path, s.provider, kind, name) and not (
                    iid and iid in want_off.get(s.key, set())
                )
                routed = not sources.is_excluded(excluded, path, s.provider, kind, name) and not (
                    iid and iid in taken_off.get(s.key, set())
                )
                assert routed == today, (path, s.key, iid)


def test_parity_with_the_default_profile() -> None:
    _parity(oc.parse_profile({}), _connected())


def test_parity_with_exclusions_inclusions_and_integrations_taken_off() -> None:
    _, path, key = _provider_path_key()
    off_by_default = next((p, s.key) for p, row in source_paths.PATH_SOURCES.items() for s in row if not s.default_on)
    profile = oc.parse_profile(
        {
            "signal_sources": {
                "excluded": {path: [key]},
                "included": {off_by_default[0]: [off_by_default[1]]},
                "excluded_integrations": {key: [_A]},
            }
        }
    )
    _parity(profile, _connected())


def test_a_paused_or_unrouted_integration_feeds_nothing() -> None:
    provider, path, key = _provider_path_key()
    connected = {provider: {_A, _B}}
    one = [Route(path, key, _A)]
    _, taken_off = routed_maps.maps_from_routes(one, {(provider, _A): False, (provider, _B): False}, connected)
    assert taken_off[key] == {_B}
    every = [Route(path, key)]
    _, taken_off = routed_maps.maps_from_routes(every, {(provider, _A): True, (provider, _B): False}, connected)
    assert taken_off[key] == {_A}
    excluded, _ = routed_maps.maps_from_routes([], {(provider, _A): False}, connected)
    kind = key.split(":")[1]
    assert sources.is_excluded(excluded, path, provider, kind, key.split(":", 2)[2] if key.count(":") > 1 else "")


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemroutesrecording", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.integration
async def test_the_recording_maps_follow_the_rows_once_written() -> None:
    provider, path, key = _provider_path_key()
    kind = key.split(":")[1]
    name = key.split(":", 2)[2] if key.count(":") > 1 else ""
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        first = Integration(id=uuid.uuid4(), provider=provider, name="First", status="connected")
        second = Integration(id=uuid.uuid4(), provider=provider, name="Second", status="connected")
        session.add_all([org, first, second])
        await session.commit()

        # No row yet: the profile's maps.
        assert await sources.routed_maps(session, org.id) is None
        assert await sources.excluded_sources(session, org.id) == sources.parse_excluded(oc.parse_profile({}))

        await upgrade.write_upgrade(session, org.id, oc.parse_profile({}))
        await session.commit()
        excluded = await sources.excluded_sources(session, org.id)
        assert not sources.is_excluded(excluded, path, provider, kind, name)
        assert not (await sources.excluded_integrations(session, org.id)).get(key)

        # Pausing one integration takes it off; removing the route takes the source off the path.
        await added.set_paused(session, org.id, [SourceRef(provider, str(first.id))], True)
        await session.commit()
        assert str(first.id) in (await sources.excluded_integrations(session, org.id))[key]
        await store.remove_routes(session, org.id, [Route(path, key)])
        await session.commit()
        assert sources.is_excluded(await sources.excluded_sources(session, org.id), path, provider, kind, name)
        assert sources.cached_exclusions() is None  # the writes dropped the recorders' cache
