# SPDX-License-Identifier: Apache-2.0

"""Every inbound webhook call leaves one bounded record, whatever became of it.

Real HTTP requests through the routers, on a real PostgreSQL and Redis; runs are
really created (nothing executes them). Each test sends from an address of its
own and reads the calls of that address.
"""

import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import integration_notifications, webhook_calls, webhooks
from app.channels import base as channel_base
from app.channels import discord, google_chat, slack, teams, whatsapp
from app.core.config import settings
from app.core.database import async_session
from app.core.security import encrypt_value
from app.models.agent import Agent
from app.models.agent_account import AgentAccount, AgentAccountSubscription
from app.models.assignment import AssignmentRun
from app.models.channel_bot import ChannelBot
from app.models.ctem_signal_source import CtemSignalSource
from app.models.flow_run import FlowRun
from app.models.integration import Integration
from app.models.user import User
from app.services import assignment_engine, slack_events, webhook_call_store
from app.services.ctem.signals import signal_inbox as ctem_signal_inbox
from app.services.webhook_call_views import checked_filter
from tests.agentic_gate_stub import stub_agentic_gate
from tests.inbound_webhook_world import (
    CHALLENGE,
    OTHER,
    SECRET,
    World,
    _github,
    _issue,
    _linkedin,
    _listener,
    _oauth_default,
    _post,
    _slack,
    _token,
    _world,
)
from tests.test_flow_runner_postgres import _seed as seed_flow

pytestmark = pytest.mark.integration


def _really_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the recorders of ``_world``: the runs of these tests exist, never scheduled."""
    monkeypatch.setattr(assignment_engine, "_refuse_if_ai_disabled", AsyncMock())
    monkeypatch.setattr(assignment_engine, "_schedule_run_execution", AsyncMock())
    for module in (webhooks, integration_notifications, slack_events):
        monkeypatch.setattr(module, "trigger_assignment", assignment_engine.trigger_assignment)
    monkeypatch.setattr(webhooks, "trigger_or_queue_assignment", assignment_engine.trigger_or_queue_assignment)


async def _calls(world: World, **wanted: Any) -> webhook_call_store.Calls:
    return await webhook_call_store.read_calls(checked_filter(addresses=[world.address], **wanted), limit=200)


def _facts(calls: webhook_call_store.Calls) -> list[tuple[str, str, int]]:
    """``(verdict, outcome, count)`` of each row, whatever their order."""
    return sorted((row["verdict"], row["outcome"], row["count"]) for row in calls.rows)


@pytest.mark.asyncio
async def test_each_route_records_a_verified_a_refused_and_an_unmatched_call(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        _really_trigger(monkeypatch)
        integration, assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        await _oauth_default(world, "github", client_secret="c", webhook_secret=SECRET)
        base = f"/api/hooks/integrations/{integration.id}"
        routes = {
            "/api/hooks/providers/github": ("provider", "provider:github"),
            base: ("integration", f"integration:{integration.id}"),
            f"{base}/assignments/{assignment.id}": ("assignment", f"assignment:{assignment.id}"),
        }
        for url, (route, target) in routes.items():
            payload, headers = _issue()
            await _post(world, url, payload, _github, **headers)
            await _post(world, url, payload, _github, OTHER, **headers)
            await _post(world, url, {"zen": uuid.uuid4().hex}, _github, **{"X-GitHub-Event": "ping"})
            calls = await _calls(world, targets=(target,))
            assert _facts(calls) == [
                ("refused", "not_processed", 1),
                ("verified", "no_match", 1),
                ("verified", "runs_started", 1),
            ], url
            started = next(row for row in calls.rows if row["outcome"] == "runs_started")
            assert (started["route"], started["provider"], started["event"]) == (route, "github", "issues.opened")
            assert (started["proofs"], started["address"]) == (["signature"], world.address)
            assert started["size"] == len(json.dumps(payload))
            refused = next(row for row in calls.rows if row["verdict"] == "refused")
            # The platform's own words, whole.
            assert "GitHub signature" in refused["reason"]
            assert "***" not in refused["reason"]
            assert refused["event"] == ""

            # From the run to the call, and the reverse.
            async with world.sessions() as db:
                run = await db.get(AssignmentRun, uuid.UUID(started["runs"][0]))
            assert run is not None
            assert (run.trigger_context or {})["webhook_call_id"] == started["id"]
            by_run = await webhook_call_store.read_calls(checked_filter(run_id=started["runs"][0]))
            assert [row["id"] for row in by_run.rows] == [started["id"]]


@pytest.mark.asyncio
async def test_assignment_webhook_unknown_targets_and_duplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        _really_trigger(monkeypatch)
        _integration, assignment = await _listener(
            world, "github", "", integration_secret=None, trigger={"webhook_secret": SECRET}
        )
        url = f"/api/hooks/assignments/{assignment.id}"
        payload = {"n": uuid.uuid4().hex}
        await _post(world, url, payload, _token)
        await _post(world, url, payload, _token)
        await _post(world, url, payload)
        unknown = uuid.uuid4()
        await _post(world, f"/api/hooks/assignments/{unknown}", payload)
        await _post(world, "/api/hooks/assignments/not-an-id", payload)
        calls = await _calls(world)
        assert _facts(calls) == [
            ("refused", "not_processed", 1),
            ("refused", "not_processed", 1),
            ("refused", "not_processed", 1),
            ("verified", "duplicate", 1),
            ("verified", "runs_started", 1),
        ]
        assert next(row for row in calls.rows if row["runs"])["proofs"] == ["token"]
        assert any("X-Webhook-Token" in row["reason"] for row in calls.rows)
        assert not any("***" in row["reason"] for row in calls.rows)
        assert {row["target"] for row in calls.rows} == {f"assignment:{assignment.id}", f"assignment:{unknown}", ""}


@pytest.mark.asyncio
async def test_a_verified_call_the_platform_starts_nothing_for_is_not_a_refused_sender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No licence for agentic AI here: the sender is told what a refusal is told, the administrator the truth."""
    async with _world(monkeypatch) as world:
        integration, _assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        monkeypatch.setattr(webhooks, "trigger_assignment", assignment_engine.trigger_assignment)
        stub_agentic_gate(monkeypatch, "No licence for agentic AI")
        payload, headers = _issue()
        await _post(world, f"/api/hooks/integrations/{integration.id}", payload, _github, **headers)
        calls = await _calls(world)
        assert _facts(calls) == [("verified", "not_started", 1)]


@pytest.mark.asyncio
async def test_a_trigger_filter_reads_filtered(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        trigger = {"provider": "slack", "event": "new_slack_message", "filter": {"channel_id": "C1"}}
        await _listener(world, "slack", "", integration_secret=None, trigger=trigger)
        config = {"provider": "github", "event": "issues", "filter": {"action": "closed"}}
        integration, _assignment = await _listener(world, "github", "", integration_secret=SECRET, trigger=config)
        payload, headers = _issue()
        await _post(world, f"/api/hooks/integrations/{integration.id}", payload, _github, **headers)
        assert _facts(await _calls(world)) == [("verified", "filtered", 1)]


@pytest.mark.asyncio
async def test_notification_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        await _oauth_default(world, "slack", client_secret="c", webhook_secret=SECRET)
        await _oauth_default(world, "linkedin", client_secret=SECRET, webhook_secret=None)
        base = "/api/v1/integrations/notifications"
        message = {"type": "event_callback", "event": {"type": "message", "channel": "C1", "ts": "1.2", "user": "U"}}
        await _post(world, f"{base}/slack", message, _slack)
        # Unsigned while a secret is stored: taken unless the platform requires the verification.
        await _post(world, f"{base}/slack", message)
        monkeypatch.setattr(settings, "integration_notifications_require_verification", True)
        await _post(world, f"{base}/slack", message)
        await _post(world, f"{base}/slack", {"type": "url_verification", "challenge": "c"}, _slack)
        await _post(world, f"{base}/linkedin", {"notifications": [{"action": "LIKE"}]}, _linkedin)
        await _post(world, f"{base}/linkedin", {"notifications": []}, _linkedin, OTHER)
        unknown = {"subscriptionId": str(uuid.uuid4()), "clientState": "x", "resource": "me/messages/1"}
        await _post(world, f"{base}/microsoft", {"value": [unknown]})
        # A URL check in GET is no call.
        await world.client.get(f"{base}/linkedin", params={"challengeCode": CHALLENGE})
        per_target = {
            name: _facts(await _calls(world, targets=(f"notification:{name}",)))
            for name in ("slack", "linkedin", "microsoft")
        }
    assert per_target == {
        "slack": [
            ("refused", "not_processed", 1),
            ("unverified", "no_match", 1),
            ("url_check", "not_processed", 1),
            ("verified", "no_match", 1),
        ],
        "linkedin": [("refused", "not_processed", 1), ("verified", "no_match", 1)],
        "microsoft": [("refused", "not_processed", 1)],
    }


@pytest.mark.asyncio
async def test_channel_and_agent_account_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1 import agent_accounts
    from app.channels import telegram

    async with _world(monkeypatch) as world:
        application = world.client._transport.app  # type: ignore[attr-defined]
        application.include_router(telegram.router, prefix="/api/v1/channels")
        application.include_router(agent_accounts.notification_router, prefix="/api/v1/agent-accounts")
        async with world.sessions() as db:
            db.add(
                ChannelBot(
                    provider="telegram_bot",
                    name="Bot",
                    status="connected",
                    is_company_managed=True,
                    api_key_enc=encrypt_value("bot-token"),
                    extra_config_enc=encrypt_value(json.dumps({"webhook_secret_token": SECRET})),
                )
            )
            await db.commit()
        url = "/api/v1/channels/telegram/webhook"
        await _post(world, url, {"update_id": 1}, **{"X-Telegram-Bot-Api-Secret-Token": SECRET})
        await _post(world, url, {"update_id": 1})
        base = "/api/v1/agent-accounts/notifications"
        notification = {"value": [{"subscriptionId": "s", "clientState": "x", "resource": "r"}]}
        await _post(world, f"{base}/microsoft_teams", notification)
        async with world.sessions() as db:
            owner = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", full_name="O", role="user")
            db.add(owner)
            await db.flush()
            agent = Agent(name="A", slug=f"a-{uuid.uuid4().hex[:8]}", persona="p", user_id=owner.id)
            integration = Integration(
                user_id=owner.id, provider="microsoft", auth_type="oauth", name="M", status="connected"
            )
            db.add_all([agent, integration])
            await db.flush()
            account_row = AgentAccount(
                agent_id=agent.id,
                user_id=owner.id,
                integration_id=integration.id,
                provider="microsoft_teams",
                name="Account",
            )
            db.add(account_row)
            await db.flush()
            db.add(
                AgentAccountSubscription(
                    account_id=account_row.id,
                    external_id="sub-1",
                    resource="/users/x/chats/getAllMessages",
                    client_state_enc=encrypt_value(SECRET),
                    expires_at=datetime.now(UTC) + timedelta(days=2),
                )
            )
            await db.commit()
        spawned: list[str] = []

        def _spawn(task: Any, *, name: str) -> None:
            spawned.append(name)
            task.close()

        monkeypatch.setattr(channel_base, "spawn_channel_task", _spawn)
        proven = {"subscriptionId": "sub-1", "clientState": SECRET, "changeType": "created"}
        await _post(world, f"{base}/microsoft_teams", {"value": [proven | {"resource": "chats('19:a')/messages('1')"}]})
        await _post(world, f"{base}/nobody", {})
        channel = _facts(await _calls(world, targets=("channel:telegram",)))
        account = await _calls(world, targets=("agent_account:microsoft_teams",))
        unknown = next(row for row in (await _calls(world)).rows if not row["target"])
    assert channel == [("refused", "not_processed", 1), ("verified", "handled", 1)]
    assert _facts(account) == [("refused", "not_processed", 1), ("verified", "handled", 1)]
    assert {row["reason_code"] for row in account.rows} == {"unknown_subscription", ""}
    assert spawned == ["agent-account-notification"]
    # A name of the caller's own is never written down.
    assert (unknown["reason_code"], unknown["provider"]) == ("no_receiver", "")


@pytest.mark.asyncio
async def test_each_chat_channel_records_the_proof_of_its_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    key = Ed25519PrivateKey.generate()
    public_key = key.public_key().public_bytes_raw().hex()

    def _discord(body: bytes, _secret: str) -> dict[str, str]:
        return {"X-Signature-Ed25519": key.sign(b"1" + body).hex(), "X-Signature-Timestamp": "1"}

    def _bearer(_body: bytes, secret: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {secret}"}

    def _reads(value: object) -> AsyncMock:
        return AsyncMock(return_value=value)

    monkeypatch.setattr(discord, "_get_discord_creds", _reads({"public_key": public_key}))
    monkeypatch.setattr(google_chat, "_get_googlechat_creds", _reads({"project_number": "1"}))
    monkeypatch.setattr(google_chat, "_verify_google_chat_jwt", lambda token, _audience: token == SECRET)
    monkeypatch.setattr(teams, "_get_teams_app_id", _reads("app"))
    monkeypatch.setattr(teams, "_verify_botframework_jwt", lambda token, _audience: token == SECRET)
    monkeypatch.setattr(whatsapp, "_get_whatsapp_creds", _reads(("t", "p", "v", SECRET)))
    monkeypatch.setattr(slack, "_get_slack_bot_creds", _reads(("t", SECRET)))
    routes: dict[str, tuple[str, dict[str, Any], Any, str]] = {
        "discord": ("/discord/interactions", {"type": 2}, _discord, "signature"),
        "googlechat": ("/googlechat/webhook", {"type": "REMOVED_FROM_SPACE"}, _bearer, "signed_token"),
        "teams": ("/teams/messages", {"type": "conversationUpdate"}, _bearer, "signed_token"),
        "whatsapp": ("/whatsapp/webhook", {"entry": []}, _github, "signature"),
        "slack": (
            "/slack/events",
            {"type": "event_callback", "event": {"type": "message", "bot_id": "B"}},
            _slack,
            "signature",
        ),
    }
    async with _world(monkeypatch) as world:
        application = world.client._transport.app  # type: ignore[attr-defined]
        for module in (discord, google_chat, teams, whatsapp, slack):
            application.include_router(module.router, prefix="/api/channels")
        for channel, (path, payload, sign, proof) in routes.items():
            await _post(world, f"/api/channels{path}", payload, sign)
            await _post(world, f"/api/channels{path}", payload)
            calls = await _calls(world, targets=(f"channel:{channel}",))
            assert _facts(calls) == [("refused", "not_processed", 1), ("verified", "handled", 1)], channel
            proofs = {row["verdict"]: (row["proofs"], row["reason_code"]) for row in calls.rows}
            assert proofs == {"verified": ([proof], ""), "refused": ([], "not_authenticated")}, channel


@pytest.mark.asyncio
async def test_flow_and_signal_source_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    trigger = {"id": "t1", "kind": "trigger.webhook", "position": {"x": 0, "y": 0}, "config": {"path": "alerts"}}
    graph = {"nodes": [trigger], "edges": [], "viewport": {"x": 0, "y": 0, "zoom": 1}}
    monkeypatch.setattr(ctem_signal_inbox, "accept", AsyncMock())
    async with _world(monkeypatch) as world:
        async with world.sessions() as db:
            _user, flow = await seed_flow(db, graph=graph)  # type: ignore[no-untyped-call]
            flow.status, flow.webhook_secret = "active", SECRET
            await db.commit()
        url = f"/api/hooks/flows/{flow.id}/alerts"
        for sign in (_token, _token, None):
            await _post(world, url, {"n": uuid.uuid4().hex}, sign)
        of_flow = await _calls(world, targets=(f"flow:{flow.id}",))
        # The second call came while the run of the first was still active.
        assert _facts(of_flow) == [
            ("refused", "not_processed", 1),
            ("verified", "not_started", 1),
            ("verified", "runs_started", 1),
        ]
        assert {row["outcome"]: row["reason_code"] for row in of_flow.rows} == {
            "not_processed": "not_authenticated",
            "not_started": "runs_busy",
            "runs_started": "",
        }
        started = next(row for row in of_flow.rows if row["runs"])
        async with world.sessions() as db:
            run = await db.get(FlowRun, uuid.UUID(started["runs"][0]))
        assert run is not None
        assert (run.trigger_context or {})["webhook_call_id"] == started["id"]

        integration, _assignment = await _listener(world, "opencti", "x", integration_secret=SECRET)
        async with world.sessions() as db:
            source = CtemSignalSource(
                provider="opencti", kind="notifier", integration_id=integration.id, enabled=True, state={}
            )
            db.add(source)
            await db.commit()
        url = f"/api/hooks/integrations/{integration.id}/signal-sources/{source.id}"
        for sign in (_token, None):
            await _post(world, url, {"n": uuid.uuid4().hex}, sign)
        # Named by the integration it belongs to, whose secret it is checked with.
        of_source = await _calls(world, targets=(f"integration:{integration.id}",))
        assert _facts(of_source) == [("refused", "not_processed", 1), ("verified", "handled", 1)]
        assert {row["route"] for row in of_source.rows} == {"signal_source"}


@pytest.mark.asyncio
async def test_no_secret_header_or_body_reaches_the_record_the_answers_or_the_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with _world(monkeypatch) as world:
        _really_trigger(monkeypatch)
        integration, _assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        async with world.sessions() as db:
            admin = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", full_name="A", role="admin")
            db.add(admin)
            await db.commit()
        body_marker, header_marker = f"body{uuid.uuid4().hex}", f"header{uuid.uuid4().hex}"
        payload, headers = _issue()
        payload["secret_text"] = body_marker
        headers |= {"Authorization": f"Bearer {header_marker}", "Cookie": header_marker, "X-Custom": header_marker}
        base = f"/api/hooks/integrations/{integration.id}"
        await _post(world, base, payload, _token, **headers)
        await _post(world, base, payload, _token, OTHER, **headers)

        calls = await _calls(world)
        assert next(row for row in calls.rows if row["runs"])["proofs"] == ["token"]
        async with world.sessions() as db:
            stored = [
                str((await db.execute(text(query))).scalar_one())
                for query in (
                    "SELECT json_agg(t)::text FROM webhook_calls t",
                    "SELECT json_agg(t)::text FROM webhook_call_counts t",
                )
            ]
        assert world.address in stored[0]
        async with async_session() as db:
            answer = await _tool(db, admin, address=[world.address])
        for kept in (*stored, json.dumps(answer), repr(calls)):
            for secret in (SECRET, OTHER, body_marker, header_marker):
                assert secret not in kept
        ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("app."))
        for secret in (SECRET, OTHER, body_marker, header_marker):
            assert secret not in ours


async def _tool(db: AsyncSession, user: User, **args: Any) -> dict[str, Any]:
    from app.services.platform_insights.scope import load_scope
    from app.services.platform_insights.webhook_calls import query_webhook_calls

    return await query_webhook_calls(db, await load_scope(db, str(user.id)), args)


@pytest.mark.asyncio
async def test_only_an_administrator_reads_the_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.deps import get_current_user
    from app.core.database import get_db
    from app.services.platform_insights.scope import InsightRefusedError

    async with _world(monkeypatch) as world:
        integration, _assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        payload, headers = _issue()
        await _post(world, f"/api/hooks/integrations/{integration.id}", payload, **headers)
        async with world.sessions() as db:
            people = {
                role: User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", full_name=role, role=role)
                for role in ("admin", "user")
            }
            db.add_all(people.values())
            await db.commit()

        async def _db() -> AsyncIterator[AsyncSession]:
            async with world.sessions() as session:
                yield session

        application = world.client._transport.app  # type: ignore[attr-defined]
        application.include_router(webhook_calls.router, prefix="/api/v1/audit-logs/webhook-calls")
        application.dependency_overrides[get_db] = _db
        url = "/api/v1/audit-logs/webhook-calls"

        application.dependency_overrides[get_current_user] = lambda: people["user"]
        assert (await world.client.get(url)).status_code == 403
        async with async_session() as db:
            with pytest.raises(InsightRefusedError):
                await _tool(db, people["user"])

        application.dependency_overrides[get_current_user] = lambda: people["admin"]
        page = (await world.client.get(url, params={"address": world.address})).json()
        assert [call["target_name"] for call in page["calls"]] == [integration.name]
        assert page["senders"] == [
            {
                "address": world.address,
                "others": False,
                "total": 1,
                "verified": 0,
                "unverified": 0,
                "refused": 1,
                "url_check": 0,
            }
        ]
        assert (await world.client.get(url, params={"verdict": "unknown"})).status_code == 422
        assert (await world.client.get(url, params={"address": "nowhere"})).status_code == 422
        async with async_session() as db:
            answer = await _tool(db, people["admin"], address=[world.address])
        assert answer["verdicts"]["refused"] == 1
        assert "UNTRUSTED" in answer["calls"]
        assert integration.name in answer["calls"]


@pytest.mark.asyncio
async def test_a_run_started_twice_is_recorded_once_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(monkeypatch) as world:
        _really_trigger(monkeypatch)
        integration, assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        payload, headers = _issue()
        for _delivery in range(2):
            await _post(world, f"/api/hooks/integrations/{integration.id}", payload, _github, **headers)
        assert _facts(await _calls(world)) == [("verified", "duplicate", 1), ("verified", "runs_started", 1)]
        async with world.sessions() as db:
            runs = (
                await db.execute(select(AssignmentRun.id).where(AssignmentRun.assignment_id == assignment.id))
            ).all()
        assert len(runs) == 1
