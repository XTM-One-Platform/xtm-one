# SPDX-License-Identifier: Apache-2.0

"""#6998: a path reads the same status for a reader who cannot open its integrations as for the administrator."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.security import encrypt_value
from app.models.exposure_finding import ExposureIntake
from app.models.integration import Integration
from app.models.organization import Organization
from app.models.user import User
from app.services import exposure_findings
from app.services.builtin_tools.ctem_signals import signal_sources_report
from app.services.ctem.signals import signal_sources as sources
from app.services.ctem.signals import source_paths
from app.services.ctem.signals.route_maps import NO_INTEGRATION_PROVIDERS
from app.services.ctem.signals.stored_routes import Route, SourceRef
from app.services.ctem.sources import added_sources as added
from app.services.ctem.sources import signal_route_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

TARGET = "secret-organization"


def _listener() -> tuple[str, str, str]:
    """A path and a source any connected integration of its provider binds (nothing to provision)."""
    provisioned = {provider for provider, _ in sources.PROVISIONED_PAIRS}
    for path, row in source_paths.PATH_SOURCES.items():
        for s in row:
            if s.kind == "listener" and s.provider not in provisioned | NO_INTEGRATION_PROVIDERS:
                return s.provider, path, s.key
    raise AssertionError("no listener bound by its integration alone")


async def _read(session: AsyncSession, user: uuid.UUID, path: str, key: str) -> dict[str, Any]:
    bound = await sources.bound_sources(session, user)
    bound.integrations = await sources.provider_integrations(session, user)
    return next(s for s in sources.path_sources(path, bound) if s["key"] == key)


@pytest.mark.integration
async def test_a_reader_reads_the_status_of_the_integrations_the_organization_added() -> None:
    provider, path, key = _listener()
    async with (
        scratch_database("ctemsignalpathreader", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        admin = User(id=uuid.uuid4(), email="admin@example.test", full_name="A", hashed_password="x", role="admin")
        reader = User(id=uuid.uuid4(), email="reader@example.test", full_name="R", hashed_password="x", role="user")
        session.add_all([org, admin, reader])
        await session.flush()
        hook = {"hook_id": 7, "repo": TARGET, "events": ["another_event"]}
        routed, other = (
            Integration(
                id=uuid.uuid4(),
                provider=provider,
                name=name,
                status="connected",
                user_id=admin.id,
                extra_config_enc=encrypt_value(json.dumps({"managed_webhooks": [hook]})),
            )
            for name in ("Routed", "Private")
        )
        session.add_all([routed, other])
        await session.commit()

        # Not added yet: the reader learns nothing of an integration they cannot open.
        before = await _read(session, reader.id, path, key)
        assert not before["bound"] and before["integrations"] == []

        await added.add_sources(session, org.id, [SourceRef(provider, str(routed.id))])
        await store.add_routes(session, org.id, [Route(path, key, str(routed.id))])
        await session.commit()

        whole = await _read(session, admin.id, path, key)
        seen = await _read(session, reader.id, path, key)
        assert whole["bound"] and seen["bound"]
        assert [i["name"] for i in seen["integrations"]] == ["Routed"]
        assert {i["name"]: i["used"] for i in whole["integrations"]} == {"Routed": True, "Private": False}

        # The same state, and no organization or repository named to a reader who cannot open the integration.
        mine = next(i for i in whole["integrations"] if i["name"] == "Routed")
        theirs = seen["integrations"][0]
        assert (theirs["used"], theirs["status"], theirs["webhook_secret_set"]) == (
            mine["used"],
            mine["status"],
            mine["webhook_secret_set"],
        )
        assert len(theirs["incomplete_webhooks"]) == len(mine["incomplete_webhooks"])
        assert TARGET in str(whole) and TARGET not in str(seen)


@pytest.mark.integration
async def test_the_tool_names_an_unread_repository_only_to_who_can_open_its_integration() -> None:
    """#7158: the agent tool answers a source's read gaps under the same rule as the page."""
    path, name = "credential_leak", "secret_scanning"
    async with (
        scratch_database("ctemsignalreadgaps", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        admin = User(id=uuid.uuid4(), email="admin@example.test", full_name="A", hashed_password="x", role="admin")
        reader = User(id=uuid.uuid4(), email="reader@example.test", full_name="R", hashed_password="x", role="user")
        session.add_all([org, admin, reader])
        await session.flush()
        integration = Integration(
            id=uuid.uuid4(), provider="github", name="Routed", status="connected", user_id=admin.id
        )
        session.add(integration)
        await session.flush()
        gap = {"reason": "permission", "count": 1, "names": [TARGET], "permission": "p"}
        run = exposure_findings.run_status("2026-12-28T09:00:00+00:00", read=10, gaps={name: [gap]})
        session.add(
            ExposureIntake(integration_id=integration.id, provider="github", enabled=True, state={"last_run": run})
        )
        await added.add_sources(session, org.id, [SourceRef("github", str(integration.id))])
        key = f"github:listener:{name}"
        await store.add_routes(session, org.id, [Route(path, key, str(integration.id))])
        await session.commit()

        async def _row(user: uuid.UUID) -> dict[str, Any]:
            bound = await sources.bound_sources(session, user)
            bound.integrations = await sources.provider_integrations(session, user)
            (row,) = signal_sources_report(bound, path, reader_runs={})["paths"]
            return dict(row)

        mine, theirs = await _row(admin.id), await _row(reader.id)
        assert TARGET in str(mine) and mine["reader_failing"] is True
        assert TARGET not in str(theirs) and key in str(theirs)
