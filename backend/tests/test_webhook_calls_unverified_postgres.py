# SPDX-License-Identifier: Apache-2.0

"""Recording a call changes nothing to what is accepted: with no secret stored, an event is taken on every route.

Each such call reads ``unverified``, never refused and never verified. The routes
that never took an unsigned event (the Slack bot, agent accounts, a WhatsApp
gateway) are in ``test_webhook_deliveries_postgres.py``.
"""

import json
import time
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.channels import discord, google_chat, teams, telegram, whatsapp
from app.core.config import settings
from app.core.redis import redis_client
from app.models.ctem_signal_source import CtemSignalSource
from app.services import webhook_call_store, webhook_deliveries
from app.services.ctem.signals import signal_inbox as ctem_signal_inbox
from app.services.graph_notification_auth import GRAPH_SUBSCRIPTION_KEY_PREFIX
from app.services.webhook_call_views import checked_filter
from tests.inbound_webhook_world import OTHER, SECRET, World, _github, _issue, _listener, _oauth_default, _post, _world
from tests.test_flow_runner_postgres import _seed as seed_flow

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _default_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "integration_notifications_require_verification", False)
    monkeypatch.setattr(settings, "webhook_require_secret", False)


async def _recorded(world: World) -> list[tuple[str, str, str, list[str]]]:
    calls = await webhook_call_store.read_calls(checked_filter(addresses=[world.address]), limit=200)
    return [(row["route"], row["verdict"], row["outcome"], row["proofs"]) for row in calls.rows]


async def _accepted(world: World, url: str, payload: Any, **headers: str) -> None:
    answer = await _post(world, url, payload, **headers)
    assert answer.is_success, (url, answer.status_code, answer.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["provider", "integration", "assignment"])
@pytest.mark.parametrize("provider", ["github", "hubspot"])
async def test_an_integration_with_no_secret(monkeypatch: pytest.MonkeyPatch, provider: str, route: str) -> None:
    if (provider, route) == ("hubspot", "provider"):
        pytest.skip("HubSpot deliveries name their integration")
    async with _world(monkeypatch) as world:
        trigger = {"provider": "github", "event": "issues"} if provider == "github" else {"provider": provider}
        integration, assignment = await _listener(world, provider, "", integration_secret=None, trigger=trigger)
        if route == "provider":
            # The shared address is served only while the platform has an OAuth default for the provider.
            await _oauth_default(world, provider, client_secret="c", webhook_secret=None)
        url = {
            "provider": f"/api/hooks/providers/{provider}",
            "integration": f"/api/hooks/integrations/{integration.id}",
            "assignment": f"/api/hooks/integrations/{integration.id}/assignments/{assignment.id}",
        }[route]
        payload: Any
        payload, headers = _issue()
        if provider == "hubspot":
            event = {"eventId": uuid.uuid4().int % 10**9, "subscriptionType": "contact.creation", "objectId": 1}
            payload, headers = [event], {}
        await _accepted(world, url, payload, **headers)
        assert world.started == [str(assignment.id)]
        assert [(row[0], row[1], row[3]) for row in await _recorded(world)] == [(route, "unverified", [])]


@pytest.mark.asyncio
async def test_a_call_to_a_shared_address_that_is_not_served_reads_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider without the shared address, one without an OAuth default, and a name the platform does not know."""
    async with _world(monkeypatch) as world:
        for provider in ("slack", "github", "not-a-provider"):
            answer = await _post(world, f"/api/hooks/providers/{provider}", {"n": uuid.uuid4().hex})
            assert answer.status_code == 404
        assert world.started == []
        calls = await webhook_call_store.read_calls(checked_filter(addresses=[world.address]), limit=200)
        assert {(row["target"], row["verdict"], row["outcome"], row["reason_code"]) for row in calls.rows} == {
            (target, "refused", "not_processed", "no_receiver") for target in ("provider:slack", "provider:github", "")
        }
        assert "not-a-provider" not in json.dumps(calls.rows, default=str)


@pytest.mark.asyncio
async def test_an_assignment_with_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        _integration, assignment = await _listener(world, "github", "", integration_secret=None, trigger={"path": "in"})
        await _accepted(world, f"/api/hooks/assignments/{assignment.id}", {"n": uuid.uuid4().hex})
        assert world.started == [str(assignment.id)]
        assert [row[:2] for row in await _recorded(world)] == [("assignment", "unverified")]


@pytest.mark.asyncio
async def test_a_flow_and_a_signal_source_with_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    accept = AsyncMock()
    monkeypatch.setattr(ctem_signal_inbox, "accept", accept)
    trigger = {"id": "t1", "kind": "trigger.webhook", "position": {"x": 0, "y": 0}, "config": {"path": "in"}}
    graph = {"nodes": [trigger], "edges": [], "viewport": {"x": 0, "y": 0, "zoom": 1}}
    async with _world(monkeypatch) as world:
        integration, _assignment = await _listener(world, "opencti", "x", integration_secret=None)
        async with world.sessions() as db:
            _user, flow = await seed_flow(db, graph=graph)  # type: ignore[no-untyped-call]
            flow.status, flow.webhook_secret = "active", None
            source = CtemSignalSource(
                provider="opencti", kind="listener", integration_id=integration.id, enabled=True, state={}
            )
            db.add(source)
            await db.commit()
        await _accepted(world, f"/api/hooks/flows/{flow.id}/in", {"n": uuid.uuid4().hex})
        url = f"/api/hooks/integrations/{integration.id}/signal-sources/{source.id}"
        await _accepted(world, url, {"n": uuid.uuid4().hex})
        accept.assert_awaited_once()
        assert sorted(await _recorded(world)) == [
            ("flow", "unverified", "runs_started", []),
            ("signal_source", "unverified", "handled", []),
        ]


@pytest.mark.asyncio
async def test_the_provider_notifications_with_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        base = "/api/v1/integrations/notifications"
        _slack, on_slack = await _listener(world, "slack", "new_slack_message", integration_secret=None)
        event = {"type": "message", "channel": "C1", "user": "U1", "text": "hello", "ts": f"{time.time():.6f}"}
        await _accepted(
            world,
            f"{base}/slack",
            {"type": "event_callback", "event_id": f"Ev{uuid.uuid4().hex}", "team_id": "T1", "event": event},
        )
        _linkedin, on_linkedin = await _listener(
            world, "linkedin", "", integration_secret=None, trigger={"provider": "linkedin"}
        )
        notification = {"action": "COMMENT", "notificationId": uuid.uuid4().int % 10**9}
        await _accepted(
            world,
            f"{base}/linkedin",
            {"type": "ORGANIZATION_SOCIAL_ACTION_NOTIFICATIONS", "notifications": [notification]},
        )
        # A subscription recorded before its client state was kept.
        _microsoft, on_microsoft = await _listener(world, "microsoft", "new_email", integration_secret=None)
        subscription = str(uuid.uuid4())
        redis = await redis_client()
        await redis.set(f"{GRAPH_SUBSCRIPTION_KEY_PREFIX}{subscription}", str(on_microsoft.id), ex=60)
        mail = {"subscriptionId": subscription, "changeType": "created", "resource": "me/messages/1"}
        await _accepted(world, f"{base}/microsoft", {"value": [mail | {"resourceData": {"id": uuid.uuid4().hex}}]})
        assert world.started == [str(wf.id) for wf in (on_slack, on_linkedin, on_microsoft)]
        assert [(row[0], row[1], row[3]) for row in await _recorded(world)] == [("notification", "unverified", [])] * 3


@pytest.mark.asyncio
async def test_the_chat_channels_with_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discord, "_get_discord_creds", AsyncMock(return_value={"token": "t", "public_key": ""}))
    monkeypatch.setattr(google_chat, "_get_googlechat_creds", AsyncMock(return_value={"project_number": ""}))
    monkeypatch.setattr(teams, "_get_teams_app_id", AsyncMock(return_value=""))
    monkeypatch.setattr(telegram, "_get_telegram_creds", AsyncMock(return_value={"bot_token": "t"}))
    monkeypatch.setattr(whatsapp, "_get_whatsapp_creds", AsyncMock(return_value=("t", "p", "v", "")))
    routes: dict[str, dict[str, Any]] = {
        "/discord/interactions": {"type": 2},
        "/googlechat/webhook": {"type": "REMOVED_FROM_SPACE"},
        "/teams/messages": {"type": "conversationUpdate"},
        "/telegram/webhook": {"update_id": 1},
        "/whatsapp/webhook": {"entry": []},
    }
    async with _world(monkeypatch) as world:
        application = world.client._transport.app  # type: ignore[attr-defined]
        for module in (discord, google_chat, teams, telegram, whatsapp):
            application.include_router(module.router, prefix="/api/channels")
        for path, payload in routes.items():
            await _accepted(world, f"/api/channels{path}", payload)
        assert await _recorded(world) == [("channel", "unverified", "handled", [])] * len(routes)


@pytest.mark.asyncio
async def test_a_call_is_answered_the_same_when_the_record_cannot_be_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(webhook_deliveries, "_conclude", lambda *_args: 1 / 0)
    async with _world(monkeypatch) as world:
        integration, assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        url = f"/api/hooks/integrations/{integration.id}"
        payload, headers = _issue()
        assert (await _post(world, url, payload, _github, **headers)).is_success
        assert world.started == [str(assignment.id)]
        assert (await _post(world, url, payload, _github, OTHER, **headers)).status_code == 401
        assert json.dumps(await _recorded(world)) == "[]"
