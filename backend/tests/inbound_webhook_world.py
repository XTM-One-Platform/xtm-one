# SPDX-License-Identifier: Apache-2.0

"""The world of the inbound webhook tests: the real receivers on a scratch database, only the start of a run replaced."""

import hashlib
import hmac
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api.v1 import integration_notifications, webhooks
from app.core.redis import redis_client
from app.core.security import encrypt_value
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.models.integration import Integration
from app.models.oauth_default import OAuthDefault
from app.models.user import User
from app.services import slack_events, webhook_deliveries
from app.services.assignment_engine import QueuedTriggerResult
from app.services.slack_notification_auth import invalidate_slack_signing_secrets
from tests.agentic_gate_stub import stub_agentic_gate
from tests.scratch_database import ALL_TABLES, scratch_database

SECRET = "a-stored-secret-of-the-test"
OTHER = "another-secret"
CHALLENGE = "890e4665-4dfe-4ab1-b689-ed553bceeed0"

Signer = Callable[[bytes, str], dict[str, str]]


@dataclass
class World:
    client: httpx.AsyncClient
    sessions: async_sessionmaker[AsyncSession]
    started: list[str] = field(default_factory=list)
    #: The sender address of this test's requests.
    address: str = ""


def _github(body: bytes, secret: str) -> dict[str, str]:
    return {"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}


def _linkedin(body: bytes, secret: str) -> dict[str, str]:
    signed = hmac.new(secret.encode(), b"hmacsha256=" + body, hashlib.sha256).hexdigest()
    return {"X-LI-Signature": signed}


def _slack(body: bytes, secret: str) -> dict[str, str]:
    stamp = str(int(time.time()))
    base = b"v0:" + stamp.encode() + b":" + body
    signature = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": stamp, "X-Slack-Signature": signature}


def _token(_body: bytes, secret: str) -> dict[str, str]:
    return {"X-Webhook-Token": secret}


@asynccontextmanager
async def _world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    started: list[str] = []

    async def _record(*_args: object, **kwargs: object) -> str:
        started.append(str(kwargs["assignment"].id))  # type: ignore[attr-defined]
        return str(uuid.uuid4())

    async def _record_or_queue(*args: object, **kwargs: object) -> QueuedTriggerResult:
        return QueuedTriggerResult(status="ok", run_id=await _record(*args, **kwargs))

    for module in (webhooks, integration_notifications, slack_events):
        monkeypatch.setattr(module, "trigger_assignment", _record)
    monkeypatch.setattr(webhooks, "trigger_or_queue_assignment", _record_or_queue)
    stub_agentic_gate(monkeypatch)
    webhooks._invalidate_provider_routing_cache()
    invalidate_slack_signing_secrets()
    # The shared client's connections belong to the event loop of the test before: dropped, not closed on it.
    (await redis_client()).connection_pool.reset()  # type: ignore[no-untyped-call]
    # Calls another test left in the queue are not of this database.
    webhook_deliveries._pending.clear()
    application = FastAPI()
    application.include_router(webhooks.router, prefix="/api/hooks")
    application.include_router(integration_notifications.notification_router, prefix="/api/v1/integrations")
    # One address per test: each reads the calls of its own.
    address = f"2001:db8::{0x1000 + uuid.uuid4().int % 0xE000:x}"
    async with scratch_database(
        "webhook_calls", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as scratch:
        transport = httpx.ASGITransport(app=application, client=(address, 4242))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield World(client, scratch.sessions, started, address)
        await webhook_deliveries.flush()
    webhooks._invalidate_provider_routing_cache()
    invalidate_slack_signing_secrets()
    await (await redis_client()).connection_pool.disconnect(inuse_connections=True)


async def _listener(
    world: World, provider: str, event: str, *, integration_secret: str | None, trigger: dict[str, Any] | None = None
) -> tuple[Integration, Assignment]:
    """An agent bound to one integration of *provider*, with an enabled assignment on *event*."""
    async with world.sessions() as db:
        user = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", full_name="Owner", role="user")
        db.add(user)
        await db.flush()
        extra = {"webhook_secret": integration_secret} if integration_secret else {}
        integration = Integration(
            user_id=user.id,
            provider=provider,
            auth_type="api_key",
            name=f"{provider} {uuid.uuid4().hex[:6]}",
            extra_config_enc=encrypt_value(json.dumps(extra)) if extra else None,
            status="connected",
        )
        db.add(integration)
        await db.flush()
        agent = Agent(
            name="Listener",
            slug=f"listener-{uuid.uuid4().hex[:8]}",
            persona="p",
            user_id=user.id,
            integration_bindings={provider: [str(integration.id)]},
        )
        db.add(agent)
        await db.flush()
        config = trigger if trigger is not None else {"provider": provider, "event": event}
        assignment = Assignment(
            agent_id=agent.id,
            user_id=user.id,
            is_company_managed=False,
            name="On event",
            trigger_type="integration_event" if "provider" in config else "webhook",
            trigger_config=config,
            prompt="Handle it.",
            enabled=True,
        )
        db.add(assignment)
        await db.commit()
    return integration, assignment


async def _oauth_default(world: World, provider: str, *, client_secret: str, webhook_secret: str | None) -> None:
    extra = encrypt_value(json.dumps({"webhook_secret": webhook_secret})) if webhook_secret else None
    async with world.sessions() as db:
        db.add(
            OAuthDefault(
                provider=provider,
                client_id_enc=encrypt_value("client-id"),
                client_secret_enc=encrypt_value(client_secret),
                extra_config_enc=extra,
            )
        )
        await db.commit()
    webhooks._invalidate_provider_routing_cache()


async def _post(
    world: World, url: str, payload: Any, sign: Signer | None = None, secret: str = SECRET, /, **headers: str
) -> httpx.Response:
    body = json.dumps(payload).encode()
    signed = sign(body, secret) if sign else {}
    return await world.client.post(url, content=body, headers={"Content-Type": "application/json", **headers, **signed})


def _issue() -> tuple[dict[str, Any], dict[str, str]]:
    return (
        {"action": "opened", "issue": {"number": 1}, "nonce": uuid.uuid4().hex},
        {"X-GitHub-Event": "issues", "X-GitHub-Delivery": str(uuid.uuid4())},
    )
