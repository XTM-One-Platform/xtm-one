# SPDX-License-Identifier: Apache-2.0

"""What the record of a webhook call says it reached, on the real receivers and a real PostgreSQL.

Every receiving route names the exact objects; one event tells apart the
assignment it started from the one that filtered it; the address is kept without
its secrets; what was deleted since keeps its name.
"""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import agent_accounts, webhook_calls, webhooks
from app.channels import base as channel_base
from app.channels import telegram
from app.core.database import async_session, get_db
from app.core.security import encrypt_value
from app.models.agent import Agent
from app.models.agent_account import AgentAccount, AgentAccountSubscription
from app.models.assignment import Assignment, AssignmentRun
from app.models.channel_bot import ChannelBot
from app.models.chat import Conversation
from app.models.ctem_signal_source import CtemSignalSource
from app.models.integration import Integration
from app.models.user import User
from app.models.webhook_call import WebhookCall, WebhookCallCount
from app.services import webhook_call_reach, webhook_call_views, webhook_deliveries
from app.services.ctem.signals import signal_inbox as ctem_signal_inbox
from app.services.webhook_call_views import checked_filter
from tests.inbound_webhook_world import SECRET, World, _github, _issue, _listener, _oauth_default, _post, _token
from tests.inbound_webhook_world import _world as webhook_world
from tests.test_flow_runner_postgres import _seed as seed_flow
from tests.test_webhook_deliveries_postgres import _really_trigger, _tool

pytestmark = pytest.mark.integration


async def _read(world: World, **wanted: Any) -> dict[str, Any]:
    await webhook_deliveries.flush()
    async with async_session() as db:
        return await webhook_call_views.read(
            db, checked_filter(addresses=[world.address], **wanted), limit=200, offset=0
        )


async def _only_call(world: World, **wanted: Any) -> dict[str, Any]:
    (call,) = (await _read(world, **wanted))["calls"]
    return dict(call)


def _outcomes(call: dict[str, Any]) -> dict[str, str]:
    """``kind:id`` of each object the call reached, and what became of it there."""
    return {f"{entry['kind']}:{entry['id']}": entry["outcome"] for entry in call["reached"]["objects"]}


async def _second_assignment(world: World, first: Assignment, **trigger: Any) -> Assignment:
    async with world.sessions() as db:
        second = Assignment(
            agent_id=first.agent_id,
            user_id=first.user_id,
            is_company_managed=False,
            name="On closing",
            trigger_type="integration_event",
            trigger_config={"provider": "github", "event": "issues", **trigger},
            prompt="Handle it.",
            enabled=True,
        )
        db.add(second)
        await db.commit()
    return second


async def _admin(world: World) -> User:
    async with world.sessions() as db:
        admin = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", full_name="A", role="admin")
        db.add(admin)
        await db.commit()
    return admin


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["provider", "integration", "assignment"])
async def test_a_hook_names_the_integration_the_agent_and_the_assignment(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    async with webhook_world(monkeypatch) as world:
        _really_trigger(monkeypatch)
        integration, assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        await _oauth_default(world, "github", client_secret="c", webhook_secret=SECRET)
        base = f"/api/hooks/integrations/{integration.id}"
        url = {
            "provider": "/api/hooks/providers/github",
            "integration": base,
            "assignment": f"{base}/assignments/{assignment.id}",
        }[route]
        payload, headers = _issue()
        await _post(world, url, payload, _github, **headers)
        call = await _only_call(world)
        started = webhook_deliveries.STARTED
        assert _outcomes(call) == {
            f"integration:{integration.id}": started,
            f"agent:{assignment.agent_id}": started,
            f"assignment:{assignment.id}": started,
        }
        by_kind = {entry["kind"]: entry for entry in call["reached"]["objects"]}
        assert by_kind["integration"]["name"] == integration.name
        assert by_kind["assignment"]["runs"] == call["runs"]
        assert (call["method"], call["url"]) == ("POST", f"http://test{url}")


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["provider", "integration"])
async def test_one_event_tells_apart_the_assignment_it_started_and_the_one_that_filtered_it(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    async with webhook_world(monkeypatch) as world:
        _really_trigger(monkeypatch)
        integration, first = await _listener(world, "github", "issues", integration_secret=SECRET)
        second = await _second_assignment(world, first, filter={"action": "closed"})
        await _oauth_default(world, "github", client_secret="c", webhook_secret=SECRET)
        url = "/api/hooks/providers/github" if route == "provider" else f"/api/hooks/integrations/{integration.id}"
        payload, headers = _issue()
        await _post(world, url, payload, _github, **headers)
        # The same assignment again, its run still active and no slot free.
        monkeypatch.setattr(webhooks, "queue_busy_pushed_event", AsyncMock(return_value=None))
        payload, headers = _issue()
        await _post(world, url, payload, _github, **headers)
        started = await _only_call(world, outcomes=["runs_started"])
        held = await _only_call(world, outcomes=["not_started"])
    assert _outcomes(started)[f"assignment:{first.id}"] == "runs_started"
    assert _outcomes(started)[f"assignment:{second.id}"] == "filtered"
    # The agent of both shows what says most.
    assert _outcomes(started)[f"agent:{first.agent_id}"] == "runs_started"
    entry = next(entry for entry in held["reached"]["objects"] if entry["id"] == str(first.id))
    assert (entry["outcome"], entry["reason_code"], entry["runs"]) == ("not_started", "runs_busy", [])


@pytest.mark.asyncio
async def test_an_hour_of_filtered_calls_says_what_filtered_them_in_one_row(monkeypatch: pytest.MonkeyPatch) -> None:
    async with webhook_world(monkeypatch) as world:
        integration, assignment = await _listener(
            world,
            "github",
            "",
            integration_secret=SECRET,
            trigger={"provider": "github", "event": "issues", "filter": {"action": "closed"}},
        )
        other = await _second_assignment(world, assignment, event="pull_request", filter={"action": "closed"})
        url = f"/api/hooks/integrations/{integration.id}"
        for event in ("issues", "issues", "pull_request"):
            payload, headers = _issue()
            await _post(world, url, payload, _github, **(headers | {"X-GitHub-Event": event}))
            # One batch each: a later one is merged into what the count already says.
            await webhook_deliveries.flush()
        page = await _read(world)
        rows = page["calls"]
        assert sum(row["count"] for row in rows) == 3
        tallies: dict[str, int] = {}
        for row in rows:
            for entry in row["reached"]["objects"]:
                assert entry["outcome"] == "filtered"
                key = f"{entry['kind']}:{entry['id']}"
                tallies[key] = tallies.get(key, 0) + entry["calls"]
        assert tallies == {
            f"integration:{integration.id}": 3,
            f"agent:{assignment.agent_id}": 3,
            f"assignment:{assignment.id}": 2,
            f"assignment:{other.id}": 1,
        }
        assert {f"{choice['kind']}:{choice['id']}": choice["count"] for choice in page["reached"]} == tallies
        # Filtered on one assignment, the row counts its calls alone.
        narrowed = await _read(world, reached=[f"assignment:{other.id}"])
        assert [row["count"] for row in narrowed["calls"]] == [1]
        assert narrowed["outcomes"]["filtered"] == 1
        assert (await _read(world, reached=[f"assignment:{uuid.uuid4()}"]))["calls"] == []


@pytest.mark.asyncio
async def test_a_notification_names_the_integration_and_the_assignment(monkeypatch: pytest.MonkeyPatch) -> None:
    async with webhook_world(monkeypatch) as world:
        _really_trigger(monkeypatch)
        trigger = {"provider": "slack", "event": "new_slack_message"}
        integration, assignment = await _listener(world, "slack", "", integration_secret=None, trigger=trigger)
        message = {
            "type": "event_callback",
            "event": {
                "type": "message",
                "channel": "C1",
                "ts": f"{uuid.uuid4().int % 10**9}.2",
                "user": "U",
                "text": "x",
            },
        }
        # Unsigned and no secret stored: taken, on the integration the trigger names.
        async with world.sessions() as db:
            await db.execute(
                update(Assignment)
                .where(Assignment.id == assignment.id)
                .values(trigger_config={**trigger, "integration_id": str(integration.id)})
            )
            await db.commit()
        await _post(world, "/api/v1/integrations/notifications/slack", message)
        call = await _only_call(world)
    assert _outcomes(call)[f"assignment:{assignment.id}"] == "runs_started"
    assert f"agent:{assignment.agent_id}" in _outcomes(call)
    assert (call["route"], call["event"]) == ("notification", "message")


async def _teams_account(world: World) -> tuple[AgentAccount, Integration]:
    async with world.sessions() as db:
        owner = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", full_name="O", role="user")
        db.add(owner)
        await db.flush()
        agent = Agent(name="Answers", slug=f"a-{uuid.uuid4().hex[:8]}", persona="p", user_id=owner.id)
        integration = Integration(
            user_id=owner.id, provider="microsoft", auth_type="oauth", name="M", status="connected"
        )
        db.add_all([agent, integration])
        await db.flush()
        account = AgentAccount(
            agent_id=agent.id,
            user_id=owner.id,
            integration_id=integration.id,
            provider="microsoft_teams",
            name="Front desk",
        )
        db.add(account)
        await db.flush()
        db.add(
            AgentAccountSubscription(
                account_id=account.id,
                external_id="sub-1",
                resource="/users/x/chats/getAllMessages",
                client_state_enc=encrypt_value(SECRET),
                expires_at=datetime.now(UTC) + timedelta(days=2),
            )
        )
        await db.commit()
    return account, integration


@pytest.mark.asyncio
async def test_an_agent_account_call_names_the_account_its_agent_and_the_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(channel_base, "spawn_channel_task", lambda task, *, name: task.close())
    async with webhook_world(monkeypatch) as world:
        application = world.client._transport.app  # type: ignore[attr-defined]
        application.include_router(agent_accounts.notification_router, prefix="/api/v1/agent-accounts")
        account, integration = await _teams_account(world)
        base = "/api/v1/agent-accounts/notifications/microsoft_teams"
        proven = {"subscriptionId": "sub-1", "clientState": SECRET, "resource": "chats('19:a')/messages('1')"}
        await _post(world, base, {"value": [proven | {"changeType": "created"}]})
        call = await _only_call(world)
        assert _outcomes(call) == {
            f"agent_account:{account.id}": "handled",
            f"agent:{account.agent_id}": "handled",
            f"integration:{integration.id}": "handled",
        }
        assert call["event"] == "created"
        # An edit of a message that is not one of the account's answers is nobody's.
        await _post(world, base, {"value": [proven | {"changeType": "updated"}]})
        ignored = await _only_call(world, outcomes=["no_match"])
        assert _outcomes(ignored)[f"agent_account:{account.id}"] == "no_match"


@pytest.mark.asyncio
async def test_a_channel_call_names_its_bot_then_who_answers_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async with webhook_world(monkeypatch) as world:
        application = world.client._transport.app  # type: ignore[attr-defined]
        application.include_router(telegram.router, prefix="/api/v1/channels")
        async with world.sessions() as db:
            bots = [
                ChannelBot(
                    provider=provider,
                    name=name,
                    status="connected",
                    is_company_managed=True,
                    api_key_enc=encrypt_value("bot-token"),
                    extra_config_enc=encrypt_value(json.dumps({"webhook_secret_token": SECRET})),
                )
                for provider, name in (("telegram_bot", "Reception"), ("slack_bot", "Other"))
            ]
            agent = Agent(name="Answers", slug=f"a-{uuid.uuid4().hex[:8]}", persona="p", is_company_managed=True)
            conversation = Conversation(channel="telegram", title="what was said")
            db.add_all([*bots, agent, conversation])
            await db.commit()

        accepted = webhook_deliveries.note_proof

        def _keep(proof: str) -> None:
            accepted(proof)
            contexts.append(webhook_deliveries._current.get())

        contexts: list[Any] = []
        monkeypatch.setattr(webhook_deliveries, "note_proof", _keep)
        url = "/api/v1/channels/telegram/webhook"
        await _post(world, url, {"update_id": 1}, **{"X-Telegram-Bot-Api-Secret-Token": SECRET})
        assert _outcomes(await _only_call(world)) == {f"channel_bot:{bots[0].id}": "handled"}

        # The message is answered once the call is: by a task that kept the call it came with.
        token = webhook_deliveries._current.set(contexts[0])
        try:
            for _twice in range(2):
                webhook_deliveries.note_handed(webhook_deliveries.AGENT, agent.id)
                webhook_deliveries.note_handed(webhook_deliveries.CONVERSATION, conversation.id)
            # The bot of another channel an answer goes out by is not what the call reached.
            assert (await channel_base.get_channel_bot("slack_bot")).id == bots[1].id
        finally:
            webhook_deliveries._current.reset(token)
        call = await _only_call(world)
        assert _outcomes(call) == {
            f"channel_bot:{bots[0].id}": "handled",
            f"agent:{agent.id}": "handled",
            f"conversation:{conversation.id}": "handled",
        }
        assert "what was said" not in json.dumps(call)


@pytest.mark.asyncio
async def test_a_flow_and_a_signal_source_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    trigger = {"id": "t1", "kind": "trigger.webhook", "position": {"x": 0, "y": 0}, "config": {"path": "alerts"}}
    graph = {"nodes": [trigger], "edges": [], "viewport": {"x": 0, "y": 0, "zoom": 1}}
    monkeypatch.setattr(ctem_signal_inbox, "accept", AsyncMock())
    async with webhook_world(monkeypatch) as world:
        async with world.sessions() as db:
            _user, flow = await seed_flow(db, graph=graph)  # type: ignore[no-untyped-call]
            flow.status, flow.webhook_secret = "active", SECRET
            await db.commit()
        for _call in range(2):
            await _post(world, f"/api/hooks/flows/{flow.id}/alerts", {"n": uuid.uuid4().hex}, _token)
        rows = (await _read(world, reached=[f"flow:{flow.id}"]))["calls"]
        assert {entry["outcome"]: entry["reason_code"] for row in rows for entry in row["reached"]["objects"]} == {
            "runs_started": "",
            "not_started": "runs_busy",
        }

        integration, _assignment = await _listener(world, "opencti", "x", integration_secret=SECRET)
        async with world.sessions() as db:
            source = CtemSignalSource(
                provider="opencti", kind="notifier", integration_id=integration.id, enabled=True, state={}
            )
            db.add(source)
            await db.commit()
        url = f"/api/hooks/integrations/{integration.id}/signal-sources/{source.id}"
        await _post(world, url, {"n": uuid.uuid4().hex}, _token)
        call = await _only_call(world, reached=[f"signal_source:{source.id}"])
        assert _outcomes(call) == {f"integration:{integration.id}": "handled", f"signal_source:{source.id}": "handled"}
        named = next(entry for entry in call["reached"]["objects"] if entry["kind"] == "signal_source")
        assert (named["name"], named["source_key"]) == ("OpenCTI", f"opencti:{integration.id}")


@pytest.mark.asyncio
async def test_the_address_is_kept_without_the_secrets_it_carries(monkeypatch: pytest.MonkeyPatch) -> None:
    async with webhook_world(monkeypatch) as world:
        integration, _assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        admin = await _admin(world)
        in_query, in_path, lone = (f"{word}{uuid.uuid4().hex}" for word in ("query", "path", "lone"))
        base = f"/api/hooks/integrations/{integration.id}"
        await _post(world, f"{base}?token={in_query}&event=issues&{lone}", {"n": 1})
        await _post(world, f"/api/hooks/assignments/{in_path}", {"n": 1})
        await _post(world, f"/api/hooks/providers/{in_path}", {"n": 1})
        await _post(world, f"/api/hooks/flows/{uuid.uuid4()}/{in_path}", {"n": 1})
        page = await _read(world)
        urls = sorted(call["url"] for call in page["calls"])
        assert f"http://test{base}?token=***&event=***&***" in urls
        assert {"http://test/api/hooks/assignments/***", "http://test/api/hooks/providers/***"} <= set(urls)
        assert any("/api/hooks/flows/" in url and url.endswith("/***") for url in urls)
        async with world.sessions() as db:
            stored = [
                str((await db.execute(text(query))).scalar_one())
                for query in (
                    "SELECT json_agg(t)::text FROM webhook_calls t",
                    "SELECT coalesce(json_agg(t), '[]')::text FROM webhook_call_counts t",
                )
            ]
        async with async_session() as db:
            answer = await _tool(db, admin, address=[world.address])
        for kept in (*stored, json.dumps(page), json.dumps(answer)):
            for secret in (in_query, in_path, lone):
                assert secret not in kept


@pytest.mark.asyncio
async def test_a_long_address_is_cut_and_a_forwarded_host_is_read_only_when_trusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import security_options

    async with webhook_world(monkeypatch) as world:
        url = f"/api/hooks/assignments/{uuid.uuid4()}"
        headers = {"X-Forwarded-Host": "platform.example.com", "X-Forwarded-Proto": "https"}
        await _post(world, url, {}, **headers)
        assert (await _only_call(world))["url"] == f"http://test{url}"
        read = security_options.security_option
        monkeypatch.setattr(
            security_options, "security_option", lambda name: True if name == "trust_proxy_headers" else read(name)
        )
        long = "&".join(f"{'name' * 9}{chr(97 + n)}=1" for n in range(26))
        await _post(world, f"{url}?{long}", {}, **headers)
        await webhook_deliveries.flush()
        async with async_session() as db:
            page = await webhook_call_views.read(db, checked_filter(), limit=200, offset=0)
        longest = max((call["url"] for call in page["calls"]), key=len)
    assert longest.startswith("https://platform.example.com/api/hooks/assignments/")
    assert len(longest) <= webhook_deliveries.MAX_URL_CHARS


@pytest.mark.asyncio
async def test_what_was_deleted_since_keeps_its_name_and_a_refused_call_names_no_unknown_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with webhook_world(monkeypatch) as world:
        _really_trigger(monkeypatch)
        integration, assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        payload, headers = _issue()
        await _post(world, f"/api/hooks/integrations/{integration.id}", payload, _github, **headers)
        await _post(world, f"/api/hooks/assignments/{uuid.uuid4()}", {})
        await webhook_deliveries.flush()
        async with world.sessions() as db:
            await db.execute(delete(AssignmentRun).where(AssignmentRun.assignment_id == assignment.id))
            await db.execute(delete(Assignment).where(Assignment.id == assignment.id))
            await db.execute(delete(Agent).where(Agent.id == assignment.agent_id))
            await db.execute(update(Integration).where(Integration.id == integration.id).values(name="Renamed"))
            await db.commit()
        call = await _only_call(world, verdicts=["verified"])
        assert {entry["kind"]: (entry["name"], entry["deleted"]) for entry in call["reached"]["objects"]} == {
            "integration": ("Renamed", False),
            "agent": ("Listener", True),
            "assignment": ("On event", True),
        }
        async with world.sessions() as db:
            await db.execute(delete(Integration).where(Integration.id == integration.id))
            await db.commit()
        # Still found by what it reached.
        call = await _only_call(world, reached=[f"integration:{integration.id}"])
        assert all(entry["deleted"] for entry in call["reached"]["objects"])
        refused = await _only_call(world, verdicts=["refused"])
        assert refused["reached"] == {"objects": [], "cut": False}


@pytest.mark.asyncio
async def test_a_call_recorded_before_reads_as_not_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    async with webhook_world(monkeypatch) as world:
        integration, _assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        for signed in (None, _github):
            await _post(world, f"/api/hooks/integrations/{integration.id}", {"zen": "x"}, signed)
        await webhook_deliveries.flush()
        async with world.sessions() as db:
            await db.execute(update(WebhookCall).values(method="", url="", reached=None, reached_keys=[]))
            await db.execute(update(WebhookCallCount).values(reached=None))
            await db.commit()
        rows = (await _read(world))["calls"]
        assert len(rows) == 2
        assert {(row["method"] or "", row["url"] or "", row["reached"]) for row in rows} == {("", "", None)}
        # The next calls of that hour are told, the ones before still count.
        await _post(world, f"/api/hooks/integrations/{integration.id}", {"zen": "y"}, _github)
        (hour,) = (await _read(world, verdicts=["verified"]))["calls"]
        assert (hour["count"], hour["reached"]["objects"][0]["calls"]) == (2, 1)


@pytest.mark.asyncio
async def test_names_that_cannot_be_read_never_lose_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    async with webhook_world(monkeypatch) as world:
        integration, _assignment = await _listener(world, "github", "issues", integration_secret=SECRET)
        monkeypatch.setattr(webhook_call_reach, "named", AsyncMock(side_effect=RuntimeError("down")))
        await _post(world, f"/api/hooks/integrations/{integration.id}", {"zen": "x"})
        call = await _only_call(world)
    assert (call["verdict"], call["reached"]) == ("refused", None)


@pytest.mark.asyncio
async def test_the_page_and_the_tool_filter_on_what_was_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.deps import get_current_user

    async with webhook_world(monkeypatch) as world:
        _really_trigger(monkeypatch)
        admin = await _admin(world)
        listeners = [await _listener(world, "github", "issues", integration_secret=SECRET) for _n in range(2)]
        for integration, _assignment in listeners:
            payload, headers = _issue()
            await _post(world, f"/api/hooks/integrations/{integration.id}", payload, _github, **headers)

        async def _db() -> AsyncIterator[AsyncSession]:
            async with world.sessions() as session:
                yield session

        application = world.client._transport.app  # type: ignore[attr-defined]
        application.include_router(webhook_calls.router, prefix="/calls")
        application.dependency_overrides |= {get_db: _db, get_current_user: lambda: admin}
        integration, assignment = listeners[0]
        wanted = f"agent:{assignment.agent_id}"
        page = (await world.client.get("/calls", params={"reached": wanted})).json()
        assert [row["reached"]["objects"][0]["id"] for row in page["calls"]] == [str(integration.id)]
        assert page["total"] == page["outcomes"]["runs_started"] == 1
        # Any of a kind, and one of each kind.
        both = f"{wanted},agent:{listeners[1][1].agent_id}"
        assert (await world.client.get("/calls", params={"reached": both})).json()["total"] == 2
        crossed = f"{wanted},integration:{listeners[1][0].id}"
        assert (await world.client.get("/calls", params={"reached": crossed})).json()["total"] == 0
        for unknown in ("agent:nobody", f"door:{uuid.uuid4()}"):
            assert (await world.client.get("/calls", params={"reached": unknown})).status_code == 422
        async with async_session() as db:
            answer = await _tool(db, admin, reached=[wanted])
        assert answer["total"] == 1
        assert str(assignment.id) in answer["calls"]
        assert wanted.partition(":")[2] in answer["reached"]


def test_a_list_is_cut_to_what_says_most() -> None:
    entries = [
        {"kind": "assignment", "id": str(n), "name": "", "outcome": "filtered", "reason_code": "", "runs": []}
        for n in range(webhook_call_reach.MAX_REACHED + 5)
    ]
    entries[-1]["outcome"] = "runs_started"
    kept = webhook_call_reach.merged({"objects": entries, "cut": False})
    assert (len(kept["objects"]), kept["cut"]) == (webhook_call_reach.MAX_REACHED, True)
    assert kept["objects"][0]["id"] == entries[-1]["id"]
