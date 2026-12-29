# SPDX-License-Identifier: Apache-2.0

"""Stored signal routes (#4686, slice 2): a route is checked against the compatibility table, a
custom webhook source feeds only its own path, adds are idempotent and removes tolerate absent rows.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal_route import ALL_INTEGRATIONS
from app.models.organization import Organization
from app.services import ctem_signal_route_store as store
from app.services import ctem_signal_sources as sources
from app.services.ctem.signals import stored_routes
from app.services.ctem.signals.stored_routes import Route
from app.services.ctem_signal_routes import is_routed
from tests.scratch_database import ALL_TABLES, scratch_database


def _compatible_pair() -> tuple[str, sources.Source]:
    for path, row in sources.PATH_SOURCES.items():
        for s in row:
            return path, s
    raise AssertionError("PATH_SOURCES is empty")


def _incompatible_pair() -> tuple[str, str]:
    path, source = _compatible_pair()
    for other in sources.PATH_SOURCES:
        if other != path and not any(s.key == source.key for s in sources.PATH_SOURCES[other]):
            return other, source.key
    raise AssertionError("every source feeds every path")


def test_a_compatible_route_passes_the_check() -> None:
    path, source = _compatible_pair()
    store.check(Route(path, source.key), {})


def test_a_source_that_cannot_feed_the_path_is_refused() -> None:
    path, key = _incompatible_pair()
    with pytest.raises(store.RouteError, match="cannot feed"):
        store.check(Route(path, key), {})


def test_an_unknown_path_is_refused() -> None:
    _, source = _compatible_pair()
    with pytest.raises(store.RouteError, match="Unknown trigger path"):
        store.check(Route("no_such_path", source.key), {})


def test_a_webhook_source_feeds_only_its_own_path() -> None:
    key = f"{store.WEBHOOK_KEY_PREFIX}{uuid.uuid4()}"
    store.check(Route("new_exposure", key), {key: "new_exposure"})
    with pytest.raises(store.RouteError, match="does not feed"):
        store.check(Route("code_flaw", key), {key: "new_exposure"})
    with pytest.raises(store.RouteError, match="does not feed"):
        store.check(Route("new_exposure", key), {})


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemsignalroutes", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.integration
async def test_routes_are_added_once_removed_and_read_back() -> None:
    path, source = _compatible_pair()
    integration = "11111111-1111-4111-8111-111111111111"
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()

        added = await store.add_routes(
            session, org.id, [Route(path, source.key), Route(path, source.key, integration.upper())], created_by="u1"
        )
        assert sorted(added) == sorted([Route(path, source.key), Route(path, source.key, integration)])
        # The same routes again write nothing.
        assert await store.add_routes(session, org.id, [Route(path, source.key)]) == []
        await session.commit()

        routes = await stored_routes.load_routes(session, org.id)
        assert routes == {Route(path, source.key, ALL_INTEGRATIONS), Route(path, source.key, integration)}
        assert is_routed(routes, path, source.provider, source.kind, source.name, "any-other")
        rows = await store.list_rows(session, org.id)
        assert {r["origin"] for r in rows} == {"person"} and {r["created_by"] for r in rows} == {"u1"}

        assert await store.remove_routes(session, org.id, [Route(path, source.key), Route(path, "x:y")]) == 1
        await session.commit()
        assert await stored_routes.load_routes(session, org.id) == {Route(path, source.key, integration)}


@pytest.mark.integration
async def test_one_refused_route_writes_nothing() -> None:
    path, source = _compatible_pair()
    bad_path, bad_key = _incompatible_pair()
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        with pytest.raises(store.RouteError):
            await store.add_routes(session, org.id, [Route(path, source.key), Route(bad_path, bad_key)])
        assert await stored_routes.load_routes(session, org.id) == set()
