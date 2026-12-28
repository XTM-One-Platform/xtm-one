"""The shared GitHub address follows the OAuth default, over real rows and the routes that store it.

A user's own GitHub integration keeps its two addresses whatever the default:
the integration's and the assignment's. ``integration``-marked, like its neighbours.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request
from starlette.types import Message

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api.v1 import settings as settings_api
from app.api.v1 import webhooks
from app.api.v1.schemas.settings import OAuthDefaultRequest
from app.core.config import settings
from app.core.security import encrypt_value
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.models.integration import Integration
from app.models.oauth_default import OAuthDefault
from app.models.user import User
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _default_mode(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "integration_notifications_require_verification", False)
    webhooks._invalidate_provider_routing_cache()
    yield
    webhooks._invalidate_provider_routing_cache()


def _request() -> Request:
    async def _receive() -> Message:
        return {"type": "http.request", "body": json.dumps({"action": "opened"}).encode(), "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/hooks",
        "headers": [(b"x-github-event", b"issues"), (b"content-type", b"application/json")],
        "query_string": b"",
        "client": ("203.0.113.7", 1234),
        "server": ("testserver", 80),
        "scheme": "http",
    }
    return Request(scope, _receive)


async def _started(call: Callable[[], Awaitable[object]]) -> set[str]:
    """The assignments *call* starts."""
    trigger = AsyncMock(side_effect=lambda **kw: f"run-{kw['assignment'].id}")
    with (
        patch.object(webhooks, "_claim_webhook_dedup_slot", AsyncMock(return_value=(False, None, None))),
        patch.object(webhooks, "_finalize_dedup", AsyncMock(side_effect=lambda _k, r: r)),
        patch.object(webhooks, "_release_webhook_dedup_slot", AsyncMock()),
        patch.object(webhooks, "trigger_assignment", new=trigger),
    ):
        await call()
    return {str(started.kwargs["assignment"].id) for started in trigger.await_args_list}


async def _seed(sessions: async_sessionmaker[AsyncSession]) -> tuple[uuid.UUID, str, str]:
    """An administrator, and an active assignment bound to their own GitHub integration."""
    async with sessions() as db:
        owner = User(
            email=f"owner-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x", full_name="owner", role="admin"
        )
        db.add(owner)
        await db.flush()
        integration = Integration(
            user_id=owner.id,
            provider="github",
            auth_type="oauth",
            name="Own GitHub app",
            client_id_enc=encrypt_value("own-app"),
            client_secret_enc=encrypt_value("own-secret"),
            uses_admin_oauth_credentials=False,
            status="connected",
        )
        db.add(integration)
        await db.flush()
        agent = Agent(
            name="Repo agent",
            slug=f"repo-{uuid.uuid4().hex[:8]}",
            user_id=owner.id,
            integration_bindings={"github": [str(integration.id)]},
        )
        db.add(agent)
        await db.flush()
        assignment = Assignment(
            agent_id=agent.id,
            user_id=owner.id,
            name="On issue",
            trigger_type="integration_event",
            trigger_config={"provider": "github", "event": "issues"},
            prompt="Triage it.",
            enabled=True,
        )
        db.add(assignment)
        await db.commit()
        return owner.id, str(integration.id), str(assignment.id)


async def test_the_shared_address_follows_the_default_and_the_own_addresses_do_not() -> None:
    async def _shared() -> None:
        await webhooks.receive_provider_webhook("github", _request())

    async def _assert_closed() -> None:
        trigger = AsyncMock()
        with patch.object(webhooks, "trigger_assignment", new=trigger), pytest.raises(HTTPException) as refused:
            await _shared()
        assert (refused.value.status_code, refused.value.detail) == (404, "Not Found")
        trigger.assert_not_awaited()

    async with scratch_database(
        "shared_provider_address",
        tables=ALL_TABLES,
        extensions=("vector",),
        skip_without_extensions=True,
    ) as scratch:
        owner_id, integration_id, assignment_id = await _seed(scratch.sessions)

        async def _assert_own_addresses_start_it() -> None:
            assert await _started(lambda: webhooks.receive_integration_webhook(integration_id, _request())) == {
                assignment_id
            }
            assert await _started(
                lambda: webhooks.receive_assignment_webhook(integration_id, assignment_id, _request())
            ) == {assignment_id}

        await _assert_closed()
        await _assert_own_addresses_start_it()

        # Stored through the route: served without waiting for the snapshot's lifetime.
        with patch.object(webhooks, "_PROVIDER_ROUTING_SIG_RETRY_MIN_AGE_SECONDS", 0.0):
            async with scratch.sessions() as db:
                owner = await db.get(User, owner_id)
                body = OAuthDefaultRequest(provider="github", client_id="admin-app", client_secret="admin-secret")
                await settings_api.upsert_oauth_default(body=body, request=_request(), user=owner, db=db)
            # No webhook secret on it: an unsigned event is accepted, as before.
            assert await _started(_shared) == {assignment_id}

        async with scratch.sessions() as db:
            owner = await db.get(User, owner_id)
            await settings_api.delete_oauth_default(provider="github", request=_request(), user=owner, db=db)
            assert (await db.execute(select(OAuthDefault))).first() is None
        await _assert_closed()
        await _assert_own_addresses_start_it()
