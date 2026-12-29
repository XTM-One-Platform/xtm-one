# SPDX-License-Identifier: Apache-2.0

"""#6987: "Use on this path" changes what the recording points read, routes in force or not."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.integration import Integration
from app.models.organization import Organization
from app.models.user import User
from app.services.ctem.repairs import signal_routes_upgrade as upgrade
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import source_paths, stored_routes
from app.services.ctem.signals.route_maps import NO_INTEGRATION_PROVIDERS
from app.services.ctem.signals.stored_routes import Route, SourceRef
from app.services.ctem.sources import added_sources as added
from app.services.ctem.sources import signal_path_use as path_use
from app.services.ctem.sources import signal_route_store as store
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database


def _source(*, default_on: bool) -> tuple[str, str, str]:
    for path, row in source_paths.PATH_SOURCES.items():
        for s in row:
            if s.default_on is default_on and s.provider not in NO_INTEGRATION_PROVIDERS:
                return s.provider, path, s.key
    raise AssertionError(f"no source with default_on={default_on}")


def _source_of_two_paths() -> tuple[str, str, str, str]:
    seen: dict[str, str] = {}
    for path, row in source_paths.PATH_SOURCES.items():
        for s in row:
            if s.provider in NO_INTEGRATION_PROVIDERS:
                continue
            if s.key in seen:
                return s.provider, seen[s.key], path, s.key
            seen[s.key] = path
    raise AssertionError("no source feeds two paths")


def test_the_profile_lists_follow_the_switch() -> None:
    start = {"excluded": {"a": ["x:pass"], "b": ["y:pass"]}, "pirs": {"c": ["p"]}}
    off = path_use.with_path_use(start, "a", "w:pass", False, default_on=True)
    assert off == {"excluded": {"a": ["w:pass", "x:pass"], "b": ["y:pass"]}, "pirs": {"c": ["p"]}}
    assert path_use.with_path_use(off, "a", "w:pass", True, default_on=True) == start
    # The last source put back drops the empty path.
    assert path_use.with_path_use(start, "a", "x:pass", True, default_on=True)["excluded"] == {"b": ["y:pass"]}
    # A source off by default goes through `included`.
    on = path_use.with_path_use(start, "a", "z:sync", True, default_on=False)
    assert on == {**start, "included": {"a": ["z:sync"]}}
    assert path_use.with_path_use(on, "a", "z:sync", False, default_on=False) == {**start, "included": {}}


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemsignalpathuse", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _organization(session: AsyncSession, provider: str) -> tuple[uuid.UUID, uuid.UUID, list[str]]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email="admin@example.test", full_name="Admin", hashed_password="x")
    rows = [
        Integration(id=uuid.uuid4(), provider=provider, name=name, status="connected") for name in ("First", "Second")
    ]
    session.add_all([org, user, *rows])
    await session.commit()
    return org.id, user.id, [str(r.id) for r in rows]


async def _used(session: AsyncSession, org: uuid.UUID, path: str, key: str) -> bool:
    """What a recording point reads, never what the switch answered."""
    excluded = await sources.excluded_sources(session, org)
    return tuple(key.split(":", 2)) not in excluded.get(path, set())


@pytest.mark.integration
@pytest.mark.parametrize("default_on", [True, False])
async def test_the_switch_changes_the_routes_in_force(default_on: bool) -> None:
    provider, path, key = _source(default_on=default_on)
    async with _database() as sessions, sessions() as session:
        org, user, ids = await _organization(session, provider)
        await added.add_sources(session, org, [SourceRef(provider, i) for i in ids])
        await session.commit()
        assert not await _used(session, org, path, key)

        on = await path_use.set_source_use(session, org, path, key, True, author_user_id=user)
        await session.commit()
        assert on.used and await _used(session, org, path, key)
        assert not (await sources.excluded_integrations(session, org)).get(key)
        assert {r.integration_id for r in on.added_routes} == set(ids)

        off = await path_use.set_source_use(session, org, path, key, False, author_user_id=user)
        await session.commit()
        assert not off.used and not await _used(session, org, path, key)
        assert set(off.removed_routes) == set(on.added_routes)


@pytest.mark.integration
async def test_switching_on_clears_an_older_exclusion_of_the_profile() -> None:
    provider, path, key = _source(default_on=True)
    async with _database() as sessions, sessions() as session:
        org, user, _ = await _organization(session, provider)
        other = next(s.key for s in source_paths.PATH_SOURCES[path] if s.key != key)
        profile = oc.parse_profile({"signal_sources": {"excluded": {path: [key, other]}}})
        await oc.save_version(session, profile, source="form", author_user_id=user, organization_id=org)
        await upgrade.write_upgrade(session, org, oc.parse_profile({}))
        await session.commit()
        assert not await _used(session, org, path, key)

        on = await path_use.set_source_use(session, org, path, key, True, author_user_id=user)
        await session.commit()
        assert on.used and await _used(session, org, path, key)
        # The other source taken off this path stays off.
        assert not await _used(session, org, path, other)


@pytest.mark.integration
async def test_an_integration_not_used_by_the_source_elsewhere_stays_unused() -> None:
    provider, first, second, key = _source_of_two_paths()
    async with _database() as sessions, sessions() as session:
        org, user, ids = await _organization(session, provider)
        await added.add_sources(session, org, [SourceRef(provider, i) for i in ids])
        await store.add_routes(session, org, [Route(first, key, ids[0])])
        await session.commit()

        on = await path_use.set_source_use(session, org, second, key, True, author_user_id=user)
        await session.commit()
        assert on.used
        assert (await sources.excluded_integrations(session, org))[key] == {ids[1]}

        await path_use.set_source_use(session, org, second, key, False, author_user_id=user)
        await session.commit()
        assert await _used(session, org, first, key)  # the other path keeps it


@pytest.mark.integration
async def test_a_source_with_no_integration_added_gets_its_connected_ones() -> None:
    provider, path, key = _source(default_on=True)
    async with _database() as sessions, sessions() as session:
        org, user, ids = await _organization(session, provider)
        # The routes are in force through another provider.
        await added.add_sources(session, org, [SourceRef(next(iter(NO_INTEGRATION_PROVIDERS)))])
        await session.commit()
        on = await path_use.set_source_use(session, org, path, key, True, author_user_id=user)
        await session.commit()
        assert {r.integration_id for r in on.added_sources} == set(ids)
        assert on.used and not (await sources.excluded_integrations(session, org)).get(key)

        # A source no connected integration can feed is refused, never reported as used.
        bare_path, bare = next(
            (p, s.key)
            for p, row in source_paths.PATH_SOURCES.items()
            for s in row
            if s.provider != provider and s.provider not in NO_INTEGRATION_PROVIDERS
        )
        with pytest.raises(path_use.SourceUseError):
            await path_use.set_source_use(session, org, bare_path, bare, True, author_user_id=user)


@pytest.mark.integration
@pytest.mark.parametrize("default_on", [True, False])
async def test_the_profile_lists_are_written_until_routes_exist(default_on: bool) -> None:
    provider, path, key = _source(default_on=default_on)
    async with _database() as sessions, sessions() as session:
        org, user, _ = await _organization(session, provider)
        for use in (not default_on, default_on):
            result = await path_use.set_source_use(session, org, path, key, use, author_user_id=user)
            await session.commit()
            assert result.used is use
            assert await _used(session, org, path, key) is use
        assert await stored_routes.load_routes(session, org) == set()


async def test_a_source_that_cannot_feed_the_path_is_refused() -> None:
    path = next(iter(source_paths.PATH_SOURCES))
    with pytest.raises(path_use.SourceUseError):
        await path_use.set_source_use(None, uuid.uuid4(), path, "nobody:pass", True, author_user_id=uuid.uuid4())  # type: ignore[arg-type]
