# SPDX-License-Identifier: Apache-2.0

"""With no secret stored, an unsigned event is accepted on every inbound webhook route.

That is the default, and the Security Audit only warns about it. The shared provider
address is served only where the provider has an OAuth default: without one it answers
404. Real HTTP requests through the routers, on a real PostgreSQL and Redis: only the
start of a run is replaced, by a recorder. The routes that never took an unsigned event (generic CTEM
sources, agent accounts, the Slack bot) are not listed here.
"""

import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api.v1 import integration_notifications, webhooks
from app.channels import discord
from app.core.config import settings
from app.core.redis import redis_client
from app.core.security import encrypt_value
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.models.ctem_signal_inbox import CtemSignalInbox
from app.models.ctem_signal_source import CtemSignalSource
from app.models.flow import FLOW_STATUS_ACTIVE, Flow
from app.models.flow_run import FlowRun
from app.models.integration import Integration
from app.models.oauth_default import OAuthDefault
from app.models.user import User
from app.services import slack_events
from app.services.assignment_engine import QueuedTriggerResult
from app.services.graph_notification_auth import GRAPH_SUBSCRIPTION_KEY_PREFIX
from app.services.slack_notification_auth import invalidate_slack_signing_secrets
from tests.agentic_gate_stub import stub_agentic_gate
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_channel_routing_logs import (
    TEXT,
    _deliver,
    _run,
    _teams_update,
    _telegram_update,
    _whatsapp_update,
)

integration_test = pytest.mark.integration


@dataclass
class World:
    client: httpx.AsyncClient
    sessions: object
    started: list[str]


@pytest.fixture(autouse=True)
def _default_mode(monkeypatch):
    monkeypatch.setattr(settings, "integration_notifications_require_verification", False)
    monkeypatch.setattr(settings, "webhook_require_secret", False)


def test_both_options_are_off_by_default():
    fields = type(settings).model_fields
    assert fields["integration_notifications_require_verification"].default is False
    assert fields["webhook_require_secret"].default is False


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
    (await redis_client()).connection_pool.reset()
    application = FastAPI()
    application.include_router(webhooks.router, prefix="/api/hooks")
    application.include_router(integration_notifications.notification_router, prefix="/api/v1/integrations")
    async with scratch_database(
        "unsigned_webhooks", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as scratch:
        transport = httpx.ASGITransport(app=application, client=("203.0.113.9", 4242))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield World(client, scratch.sessions, started)
    webhooks._invalidate_provider_routing_cache()
    invalidate_slack_signing_secrets()
    await (await redis_client()).connection_pool.disconnect(inuse_connections=True)


async def _listener(world: World, provider: str, trigger: dict, *, oauth_default: bool = False) -> tuple[str, str]:
    """An agent bound to one integration holding no secret, with one enabled assignment: both ids."""
    async with world.sessions() as db:
        user = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", full_name="Owner", role="user")
        db.add(user)
        await db.flush()
        integration = Integration(
            user_id=user.id, provider=provider, auth_type="api_key", name=f"Open {provider}", status="connected"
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
        assignment = Assignment(
            agent_id=agent.id,
            user_id=user.id,
            is_company_managed=False,
            name="On event",
            trigger_type="integration_event" if "provider" in trigger else "webhook",
            trigger_config=trigger,
            prompt="Handle it.",
            enabled=True,
        )
        db.add(assignment)
        if oauth_default:
            # An OAuth app with no webhook secret beside it.
            db.add(
                OAuthDefault(
                    provider=provider,
                    client_id_enc=encrypt_value("client-id"),
                    client_secret_enc=encrypt_value("client-secret"),
                )
            )
        await db.commit()
        return str(integration.id), str(assignment.id)


async def _post_unsigned(world: World, url: str, payload: object, **headers: str) -> httpx.Response:
    answer = await world.client.post(url, content=json.dumps(payload).encode(), headers=headers)
    assert answer.is_success, (url, answer.status_code, answer.text)
    return answer


def _issue() -> tuple[dict, dict[str, str]]:
    return (
        {"action": "opened", "issue": {"number": 1}, "nonce": uuid.uuid4().hex},
        {"X-GitHub-Event": "issues", "X-GitHub-Delivery": str(uuid.uuid4())},
    )


@integration_test
@pytest.mark.parametrize("oauth_default", [False, True])
async def test_the_provider_url(monkeypatch, oauth_default):
    async with _world(monkeypatch) as world:
        trigger = {"provider": "github", "event": "issues"}
        _integration, assignment = await _listener(world, "github", trigger, oauth_default=oauth_default)
        payload, headers = _issue()
        answer = await world.client.post("/api/hooks/providers/github", json=payload, headers=headers)
        expected = (200, [assignment]) if oauth_default else (404, [])
        assert (answer.status_code, world.started) == expected


@integration_test
async def test_the_integration_url_and_its_assignment_url(monkeypatch):
    async with _world(monkeypatch) as world:
        integration, assignment = await _listener(world, "github", {"provider": "github", "event": "issues"})
        for suffix in ("", f"/assignments/{assignment}"):
            world.started.clear()
            payload, headers = _issue()
            await _post_unsigned(world, f"/api/hooks/integrations/{integration}{suffix}", payload, **headers)
            assert world.started == [assignment], suffix


@integration_test
async def test_the_hubspot_urls(monkeypatch):
    async with _world(monkeypatch) as world:
        integration, assignment = await _listener(world, "hubspot", {"provider": "hubspot"})
        for suffix in ("", f"/assignments/{assignment}"):
            world.started.clear()
            event = {"eventId": uuid.uuid4().int % 10**9, "subscriptionType": "contact.creation", "objectId": 1}
            await _post_unsigned(world, f"/api/hooks/integrations/{integration}{suffix}", [event])
            assert world.started == [assignment], suffix


@integration_test
async def test_the_assignment_url(monkeypatch):
    async with _world(monkeypatch) as world:
        _integration, assignment = await _listener(world, "github", {"path": "in"})
        await _post_unsigned(world, f"/api/hooks/assignments/{assignment}", {"n": uuid.uuid4().hex})
        assert world.started == [assignment]


@integration_test
async def test_the_signal_source_url(monkeypatch):
    async with _world(monkeypatch) as world:
        integration, _assignment = await _listener(world, "opencti", {"provider": "opencti"})
        async with world.sessions() as db:
            source = CtemSignalSource(provider="opencti", kind="listener", integration_id=integration, enabled=True)
            db.add(source)
            await db.commit()
            source_id = str(source.id)
        url = f"/api/hooks/integrations/{integration}/signal-sources/{source_id}"
        answer = await _post_unsigned(world, url, {"n": uuid.uuid4().hex})
        async with world.sessions() as db:
            queued = (await db.execute(select(func.count()).select_from(CtemSignalInbox))).scalar_one()
        assert (answer.status_code, answer.json()["queued"], queued) == (202, True, 1)


@integration_test
async def test_the_flow_url(monkeypatch):
    graph = {
        "nodes": [
            {"id": "t", "kind": "trigger.webhook", "position": {"x": 0, "y": 0}, "config": {"path": "in"}},
            {"id": "s", "kind": "util.stop", "position": {"x": 0, "y": 0}, "config": {"result": "ok"}},
        ],
        "edges": [
            {"id": "e", "source": "t", "source_handle": "out", "target": "s", "target_handle": "in", "kind": "data"}
        ],
        "viewport": {"x": 0, "y": 0, "zoom": 1},
    }
    async with _world(monkeypatch) as world:
        async with world.sessions() as db:
            user = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", full_name="O", role="user")
            db.add(user)
            await db.flush()
            flow = Flow(user_id=user.id, name="Open flow", status=FLOW_STATUS_ACTIVE, webhook_secret=None, graph=graph)
            db.add(flow)
            await db.commit()
            flow_id = str(flow.id)
        answer = await _post_unsigned(world, f"/api/hooks/flows/{flow_id}/in", {"n": uuid.uuid4().hex})
        async with world.sessions() as db:
            runs = (await db.execute(select(FlowRun.id))).scalars().all()
        assert [str(run) for run in runs] == [answer.json()["run_id"]]


@integration_test
async def test_the_slack_notification_url(monkeypatch):
    async with _world(monkeypatch) as world:
        _integration, assignment = await _listener(world, "slack", {"provider": "slack", "event": "new_slack_message"})
        event = {"type": "message", "channel": "C1", "user": "U1", "text": "hello", "ts": f"{time.time():.6f}"}
        payload = {"type": "event_callback", "event_id": f"Ev{uuid.uuid4().hex}", "team_id": "T1", "event": event}
        await _post_unsigned(world, "/api/v1/integrations/notifications/slack", payload)
        assert world.started == [assignment]


@integration_test
async def test_the_linkedin_notification_url(monkeypatch):
    async with _world(monkeypatch) as world:
        _integration, assignment = await _listener(world, "linkedin", {"provider": "linkedin"})
        notification = {"action": "COMMENT", "notificationId": uuid.uuid4().int % 10**9}
        payload = {"type": "ORGANIZATION_SOCIAL_ACTION_NOTIFICATIONS", "notifications": [notification]}
        await _post_unsigned(world, "/api/v1/integrations/notifications/linkedin", payload)
        assert world.started == [assignment]


@integration_test
async def test_the_microsoft_notification_url_for_an_earlier_subscription_record(monkeypatch):
    async with _world(monkeypatch) as world:
        _integration, assignment = await _listener(world, "microsoft", {"provider": "microsoft", "event": "new_email"})
        subscription = str(uuid.uuid4())
        await (await redis_client()).set(f"{GRAPH_SUBSCRIPTION_KEY_PREFIX}{subscription}", assignment, ex=60)
        notification = {
            "subscriptionId": subscription,
            "changeType": "created",
            "resource": "me/messages/1",
            "resourceData": {"id": uuid.uuid4().hex},
        }
        await _post_unsigned(world, "/api/v1/integrations/notifications/microsoft", {"value": [notification]})
        assert world.started == [assignment]


@pytest.mark.parametrize(
    ("adapter", "payload"),
    [
        ("teams", _teams_update(TEXT)),
        ("telegram", _telegram_update(text=f"@copilot_bot {TEXT}", chat={"id": 42, "type": "private"})),
        ("whatsapp", _whatsapp_update({"type": "text", "text": {"body": TEXT}})),
        (
            "google_chat",
            {
                "type": "MESSAGE",
                "space": {"name": "spaces/AAA", "type": "DM"},
                "message": {"name": "spaces/AAA/messages/1", "text": TEXT, "sender": {"name": "users/123"}},
            },
        ),
    ],
)
async def test_a_channel_bot_with_its_field_empty_still_hands_the_message_over(monkeypatch, adapter, payload):
    module, spawned = await _deliver(monkeypatch, adapter, payload)
    await _run(spawned)
    assert TEXT in module.handle_message.await_args.args[0].text


async def test_the_discord_url_with_no_public_key_still_answers(monkeypatch):
    async def _creds():
        return {"token": "t", "public_key": ""}

    monkeypatch.setattr(discord, "_get_discord_creds", _creds)
    application = FastAPI()
    application.include_router(discord.router, prefix="/api/channels")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        answer = await client.post("/api/channels/discord/interactions", json={"type": 2, "data": {"name": "ask"}})
    assert (answer.status_code, answer.json()["type"]) == (200, 4)
