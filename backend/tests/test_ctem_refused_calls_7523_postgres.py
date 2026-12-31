# SPDX-License-Identifier: Apache-2.0

"""#7523 on PostgreSQL: a source whose signed calls are refused, none accepted since, reads as an error."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.core.security import encrypt_value
from app.models.ctem_added_source import ADDED_SOURCE_ORIGINS, CtemAddedSource
from app.models.ctem_integration_delivery import CtemIntegrationDelivery
from app.models.ctem_signal_route import CtemSignalRoute
from app.models.ctem_webhook_source import CtemWebhookSource
from app.models.integration import Integration
from app.models.organization import Organization
from app.models.user import User
from app.services import webhook_call_store
from app.services.builtin_tools.ctem_signals import signal_sources_report
from app.services.ctem.signals import signal_sources, source_paths
from app.services.ctem.sources import added_sources, webhook_sources
from app.services.webhook_deliveries import (
    NOT_AUTHENTICATED,
    NOT_PROCESSED,
    REFUSED,
    STARTED,
    VERIFIED,
    Delivery,
    Reached,
)
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
KNOWN, SAME_NETWORK, STRANGER = "192.0.2.10", "192.0.2.77", "198.51.100.5"
PATH = "new_vulnerability"


class _World:
    def __init__(self, db: ScratchDatabase) -> None:
        self.db = db
        self.org, self.admin, self.github, self.custom = (uuid.uuid4() for _ in range(4))

    async def call(self, *hours_ago: float, address: str = KNOWN, refused: bool = True, **more: Any) -> None:
        """The recorded calls of *address* to the GitHub integration, or to *target*."""
        kind, ref = more.get("target") or ("integration", str(self.github))
        batch = [
            Delivery(
                id=str(uuid.uuid7()),
                at=NOW - timedelta(hours=ago),
                route=kind,
                target=f"{more.get('kind', kind)}:{ref}",
                provider="github",
                address=address,
                verdict=REFUSED if refused else VERIFIED,
                outcome=NOT_PROCESSED if refused else STARTED,
                reason_code=NOT_AUTHENTICATED if refused else "",
                reached={kind: Reached(kind, ref)},
            )
            for ago in hours_ago
        ]
        await webhook_call_store.write(batch, 0, timeout=10.0)

    async def accepted(self, hours_ago: float) -> None:
        async with self.db.sessions() as session:
            await session.merge(
                CtemIntegrationDelivery(
                    provider="github",
                    integration_id=str(self.github),
                    last_delivery_at=NOW - timedelta(hours=hours_ago),
                )
            )
            await session.commit()

    async def row(self, provider: str = "github") -> dict[str, Any]:
        """The source's row of the Sources tab."""
        async with self.db.sessions() as session:
            listed = await added_sources.list_sources(session, self.org, providers=[provider], with_signals=False)
        (found,) = listed["sources"]
        return dict(found)

    async def path(self, user: uuid.UUID | None = None) -> dict[str, Any]:
        """The GitHub sources of the path as the agent tool answers them."""
        async with self.db.sessions() as session:
            bound = await signal_sources.bound_sources(session, user or self.admin)
        (found,) = signal_sources_report(bound, PATH)["paths"]
        return dict(found)


@pytest.fixture
async def world() -> AsyncIterator[_World]:
    async with scratch_database("refusedcalls", tables=ALL_TABLES, extensions=("vector",)) as db:
        found = _World(db)
        async with db.sessions() as session:
            session.add_all(
                [
                    Organization(id=found.org, name="Org", role="primary"),
                    User(id=found.admin, email="a@example.test", full_name="A", hashed_password="x", role="admin"),
                ]
            )
            await session.flush()
            session.add(
                Integration(id=found.github, provider="github", name="GitHub", status="connected", user_id=found.admin)
            )
            session.add(
                CtemWebhookSource(
                    id=found.custom,
                    name="Scanner",
                    trigger_path=PATH,
                    subject_kind="vulnerability",
                    secret_enc=encrypt_value("s"),
                    mapping={"id": "id"},
                    enabled=True,
                    last_delivery_at=NOW - timedelta(hours=50),
                )
            )
            for provider, ref in (("github", found.github), ("webhook", found.custom)):
                session.add(
                    CtemAddedSource(
                        organization_id=found.org,
                        provider=provider,
                        integration_id=str(ref),
                        origin=ADDED_SOURCE_ORIGINS[0],
                    )
                )
            keys = [s.key for s in source_paths.PATH_SOURCES[PATH] if s.provider == "github"]
            for key, ref in [(key, found.github) for key in keys] + [(f"webhook:webhook:{found.custom}", found.custom)]:
                session.add(
                    CtemSignalRoute(
                        organization_id=found.org, trigger_path=PATH, source_key=key, integration_id=str(ref)
                    )
                )
            await session.commit()
        await found.call(50, refused=False)
        await found.accepted(50)
        yield found


async def test_refused_calls_put_the_source_in_error_until_one_is_accepted(world: _World) -> None:
    assert (await world.row())["state"] == "reading"

    await world.call(40, 20, address=KNOWN)
    assert (await world.row())["state"] == "reading", "two calls are not enough"
    await world.call(3, address=SAME_NETWORK)

    row = await world.row()
    assert row["state"] == "error"
    assert row["refused_calls"] == {
        "since": (NOW - timedelta(hours=40)).isoformat(),
        "last_at": (NOW - timedelta(hours=3)).isoformat(),
    }
    path = await world.path()
    failing = [s for s in path["sources"] if s["provider"] == "github" and s["kind"] == "listener"]
    assert path["status"] == "error" and failing and {s["state"] for s in failing} == {"error"}
    (error,) = failing[0]["errors"]
    assert error["reason_code"] == "calls_refused" and error["reason_params"] == {
        "since": row["refused_calls"]["since"]
    }
    assert error["fix_route"] == f"/integrations/{world.github}" and KNOWN not in str(error)

    await world.accepted(1)
    row, path = await world.row(), await world.path()
    assert (row["state"], row["refused_calls"]) == ("reading", None)
    assert path["status"] != "error", "the next accepted call clears it"


async def test_a_stranger_never_puts_a_healthy_source_in_error(world: _World) -> None:
    await world.call(*(i / 10 for i in range(1, 60)), address=STRANGER)
    # The calls of an assignment's own address, and one refused for another reason, are not the source's.
    await world.call(5, 4, 3, 2, kind="assignment")
    assert (await world.row())["state"] == "reading"
    assert (await world.path())["status"] != "error"


async def test_a_source_that_never_accepted_a_call_has_no_known_sender(world: _World) -> None:
    async with world.db.sessions() as session:
        row = await session.get(CtemIntegrationDelivery, ("github", str(world.github)))
        await session.delete(row)
        await session.commit()
    await world.call(5, 4, 3, 2)
    assert (await world.row())["state"] == "reading"


async def test_a_reader_is_told_to_ask_an_administrator(world: _World) -> None:
    await world.call(5, 4, 3)
    async with world.db.sessions() as session:
        reader = User(id=uuid.uuid4(), email="r@example.test", full_name="R", hashed_password="x", role="user")
        session.add(reader)
        await session.commit()
        errors = await signal_sources.refused_calls(session, reader.id, {"github": {str(world.github)}})
    (error,) = errors["github"]
    assert (error["reason_code"], error["fix_route"]) == ("calls_refused_ask", "/ctem/signals")


async def test_a_custom_webhook_source_follows_the_same_rule(world: _World) -> None:
    target = ("ctem_source", str(world.custom))
    await world.call(50, refused=False, target=target)
    await world.call(9, 8, 7, target=target)

    assert (await world.row("webhook"))["state"] == "error"
    async with world.db.sessions() as session:
        rows = await webhook_sources.list_sources(session)
        refused = await webhook_sources.refused(session, rows)
        (source,) = webhook_sources.path_sources_of(rows, refused)[PATH]
        assert (source["error_count"], source["errors"][0]["reason_code"]) == (1, "calls_refused")
        assert signal_sources.path_status([source]) == "error"
        rows[0].enabled = False
        await session.commit()
        assert await webhook_sources.refused(session, rows) == {}, "one that is off is not in error"
    assert (await world.row("webhook"))["refused_calls"] is None
