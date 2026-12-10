# SPDX-License-Identifier: Apache-2.0

"""#4686 slice 2b: the sources and routes written at upgrade record exactly what records today.

* the plan's routes are ``routes_from_profile`` (parity with the exclusion lists) plus one route per
  webhook source to its path;
* the added sources are exactly the integrations the routes name; an intake switched off or a webhook
  source switched off is added paused;
* the write is skipped for an organization that already holds a source or a route, so a rerun writes
  nothing and a person's choice is never overwritten.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal_route import ALL_INTEGRATIONS
from app.models.ctem_webhook_source import CtemWebhookSource
from app.models.exposure_finding import ExposureIntake
from app.models.integration import Integration
from app.models.organization import Organization
from app.services import ctem_added_sources as added
from app.services import ctem_signal_route_store as store
from app.services import ctem_signal_routes as routes_mod
from app.services import ctem_signal_routes_upgrade as upgrade
from app.services import ctem_signal_sources as sources
from app.services import organization_context as oc
from tests.scratch_database import ALL_TABLES, scratch_database

_A = "11111111-1111-4111-8111-111111111111"
_B = "22222222-2222-4222-8222-222222222222"


def _provider_path_key() -> tuple[str, str, str]:
    """A provider needing an integration, a path its default-on source feeds, and that source's key."""
    for path, row in sources.PATH_SOURCES.items():
        for s in row:
            if s.default_on and s.provider not in routes_mod.NO_INTEGRATION_PROVIDERS:
                return s.provider, path, s.key
    raise AssertionError("no default-on source needs an integration")


def _connected() -> dict[str, set[str]]:
    providers = {s.provider for row in sources.PATH_SOURCES.values() for s in row}
    return {p: {_A, _B} for p in providers if p not in routes_mod.NO_INTEGRATION_PROVIDERS}


def test_the_plan_routes_are_the_routes_of_the_profile() -> None:
    _, path, key = _provider_path_key()
    profile = oc.parse_profile({"signal_sources": {"excluded_integrations": {key: [_A]}}})
    wanted = upgrade.plan(profile, _connected())
    assert wanted.routes == routes_mod.routes_from_profile(profile, _connected())
    assert routes_mod.Route(path, key, _B) in wanted.routes


def test_the_added_sources_are_the_integrations_the_routes_name() -> None:
    wanted = upgrade.plan(oc.parse_profile({}), _connected())
    providers = {r.source_key.split(":", 1)[0] for r in wanted.routes}
    for p in providers:
        if p in routes_mod.NO_INTEGRATION_PROVIDERS:
            assert wanted.sources[added.SourceRef(p)] is False
        else:
            assert {added.SourceRef(p, _A), added.SourceRef(p, _B)} <= set(wanted.sources)
    assert {r.provider for r in wanted.sources} == providers
    # A provider with nothing routed (no connected integration) is not added.
    assert not upgrade.plan(oc.parse_profile({}), {}).sources.keys() - {
        added.SourceRef(p) for p in routes_mod.NO_INTEGRATION_PROVIDERS
    }


def test_an_integration_taken_off_every_source_of_its_provider_is_not_added() -> None:
    provider, _, _ = _provider_path_key()
    keys = {s.key for row in sources.PATH_SOURCES.values() for s in row if s.provider == provider}
    profile = oc.parse_profile({"signal_sources": {"excluded_integrations": {k: [_A] for k in keys}}})
    wanted = upgrade.plan(profile, {provider: {_A, _B}})
    assert added.SourceRef(provider, _A) not in wanted.sources
    assert added.SourceRef(provider, _B) in wanted.sources


def test_an_intake_switched_off_or_a_webhook_switched_off_is_added_paused() -> None:
    provider, path, _ = _provider_path_key()
    hooks = [upgrade.WebhookSource(_A, path, True), upgrade.WebhookSource(_B, path, False)]
    wanted = upgrade.plan(oc.parse_profile({}), {provider: {_A, _B}}, intake_off=[_A.upper()], webhooks=hooks)
    assert wanted.sources[added.SourceRef(provider, _A)] is True
    assert wanted.sources[added.SourceRef(provider, _B)] is False
    assert wanted.sources[added.SourceRef("webhook", _A)] is False
    assert wanted.sources[added.SourceRef("webhook", _B)] is True
    for hook in (_A, _B):
        assert routes_mod.Route(path, f"webhook:webhook:{hook}", ALL_INTEGRATIONS) in wanted.routes


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemroutesupgrade", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.integration
async def test_the_upgrade_writes_once_and_never_overwrites_a_choice() -> None:
    provider, path, key = _provider_path_key()
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        on = Integration(id=uuid.uuid4(), provider=provider, name="On", status="connected")
        off = Integration(id=uuid.uuid4(), provider=provider, name="Off", status="connected")
        session.add_all([org, on, off])
        await session.flush()
        session.add(ExposureIntake(integration_id=off.id, provider=provider, enabled=False, state={}))
        hook = CtemWebhookSource(
            id=uuid.uuid4(), trigger_path=path, name="Hook", enabled=True, subject_kind="asset", secret_enc="x"
        )
        session.add(hook)
        await session.commit()

        out = await upgrade.write_upgrade(session, org.id, oc.parse_profile({}))
        await session.commit()
        assert out["skipped"] == 0 and out["paused"] == 1 and out["routes"] > 0
        state = await added.load_sources(session, org.id)
        assert state[added.SourceRef(provider, str(on.id))] is False
        assert state[added.SourceRef(provider, str(off.id))] is True
        assert state[added.SourceRef("webhook", str(hook.id))] is False
        stored = await store.load_routes(session, org.id)
        assert routes_mod.Route(path, key) in stored
        assert routes_mod.Route(path, f"webhook:webhook:{hook.id}") in stored
        expected = upgrade.plan(
            oc.parse_profile({}),
            {provider: {str(on.id), str(off.id)}},
            webhooks=[upgrade.WebhookSource(str(hook.id), path, True)],
        )
        assert stored == expected.routes

        # A person removes a source; a second run writes nothing back.
        await added.remove_sources(session, org.id, [added.SourceRef(provider, str(on.id))])
        await session.commit()
        again = await upgrade.write_upgrade(session, org.id, oc.parse_profile({}))
        assert again == {"sources": 0, "paused": 0, "routes": 0, "skipped": 1}
        assert added.SourceRef(provider, str(on.id)) not in await added.load_sources(session, org.id)
