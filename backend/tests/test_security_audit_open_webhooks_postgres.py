"""The Security Audit names every inbound webhook that accepts an event without a secret.

It reports, it refuses nothing: what each test calls open is what the route's own gate
lets through. Runs against the real schema; ``integration``-marked and skipped when
PostgreSQL is unreachable, like its neighbours.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api.v1 import security_audit
from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.channels.profile import channel_profiles
from app.core.config import settings
from app.core.security import encrypt_value
from app.integrations.webhook_adapter import webhook_adapter
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.models.channel_bot import ChannelBot
from app.models.ctem_signal_source import CtemSignalSource
from app.models.flow import FLOW_STATUS_ACTIVE, FLOW_STATUS_DRAFT, Flow
from app.models.integration import Integration
from app.models.oauth_default import OAuthDefault
from app.models.user import User
from app.services import graph_notification_auth as auth
from tests.scratch_database import ALL_TABLES, scratch_database

integration = pytest.mark.integration


@pytest.fixture(autouse=True)
def _default_mode(monkeypatch):
    monkeypatch.setattr(settings, "integration_notifications_require_verification", False)
    monkeypatch.setattr(settings, "webhook_require_secret", False)


def _scratch(name: str):
    return scratch_database(
        name,
        tables=ALL_TABLES,
        extensions=("vector",),
        skip_without_extensions=True,
        refuse_other_databases=True,
    )


def _enc(config: dict) -> str:
    return encrypt_value(json.dumps(config))


def _user(*, active: bool = True) -> User:
    return User(
        email=f"u-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="x",
        full_name="Owner",
        role="user",
        is_active=active,
    )


def _agent(owner: User, bindings: dict) -> Agent:
    slug = f"a-{uuid.uuid4().hex[:8]}"
    return Agent(name=slug, slug=slug, user_id=owner.id, enabled=True, integration_bindings=bindings)


def _on(agent: Agent, provider: str, **overrides) -> Assignment:
    fields = {
        "agent_id": agent.id,
        "user_id": agent.user_id,
        "name": f"On {provider}",
        "trigger_type": "integration_event",
        "trigger_config": {"provider": provider, "event": "x"},
        "prompt": "Handle the event.",
        "enabled": True,
    }
    return Assignment(**{**fields, **overrides})


async def _run(sessions, check) -> dict:
    findings: list = []
    async with sessions() as db:
        await check(db, findings)
    assert len({finding.id for finding in findings}) == len(findings)
    return {finding.id: finding for finding in findings}


@integration
async def test_each_integration_an_unsigned_event_can_act_on_is_named_with_its_setting() -> None:
    async with _scratch("audit_integration_webhooks") as scratch:
        async with scratch.sessions() as db:
            owner, gone = _user(), _user(active=False)
            db.add_all([owner, gone])
            await db.flush()

            def _row(name: str, provider: str, extra: dict | None = None, **fields) -> Integration:
                row = Integration(
                    id=uuid.uuid4(),
                    user_id=owner.id,
                    name=name,
                    provider=provider,
                    extra_config_enc=_enc(extra) if extra is not None else None,
                    **fields,
                )
                db.add(row)
                return row

            rows = {
                "open": _row("Open code", "github"),
                "signed": _row("Signed code", "github", {"webhook_secret": "s"}),
                "broken": _row("Broken code", "github", {"webhook_secret": ["s"]}),
                "admin": _row("Admin app code", "github", {}, uses_admin_oauth_credentials=True),
                "crm": _row("Open accounts", "hubspot", {}),
                "crm_signed": _row("Signed CRM", "hubspot", {"client_secret": "s"}),
                "mail": _row("Mailbox", "google"),
                "pages": _row("Pages", "notion"),
                "school": _row("School", "learnworlds"),
                "intel": _row("Intel", "opencti", {}),
                "off": _row("Off source", "opencti", {}),
                "unused": _row("Unused code", "github"),
                "paused": _row("Paused owner", "github"),
            }
            await db.flush()
            used = [key for key in rows if key not in ("intel", "off", "unused", "paused")]
            bindings: dict[str, list[str]] = {}
            for key in used:
                bindings.setdefault(rows[key].provider, []).append(str(rows[key].id))
            agent = _agent(owner, bindings)
            idle = _agent(owner, {"github": [str(rows["unused"].id)]})
            orphan = _agent(gone, {"github": [str(rows["paused"].id)]})
            db.add_all([agent, idle, orphan])
            await db.flush()
            db.add_all([_on(agent, provider) for provider in bindings])
            db.add_all([_on(idle, "github", enabled=False), _on(orphan, "github")])
            for key, enabled in (("intel", True), ("off", False)):
                db.add(
                    CtemSignalSource(provider="opencti", kind="listener", integration_id=rows[key].id, enabled=enabled)
                )
            await db.commit()
            ids = {key: str(row.id) for key, row in rows.items()}
        findings = await _run(scratch.sessions, security_audit._check_integration_webhooks)

    [finding] = findings.values()
    assert (finding.id, finding.severity) == ("integrations.integration_webhooks_unverified", "info")
    assert finding.title.startswith("6 integration(s)")
    assert finding.objects_total == 6
    path = "/api/hooks/integrations/"
    assert [(o.kind, o.id, o.name, o.type, o.field, o.path_to_block) for o in finding.objects] == [
        ("integration", ids["intel"], "Intel", "OpenCTI", "Webhook secret", None),
        ("integration", ids["crm"], "Open accounts", "HubSpot", "Client secret", None),
        ("integration", ids["open"], "Open code", "GitHub", "Webhook secret", None),
        # The page of an integration on the OAuth default's app leaves the field out.
        ("integration", ids["admin"], "Admin app code", "GitHub", None, path + ids["admin"]),
        ("integration", ids["mail"], "Mailbox", finding.objects[4].type, None, path + ids["mail"]),
        ("integration", ids["pages"], "Pages", "Notion", None, f"{path}{ids['pages']}/assignments/"),
    ]
    assert "a field to fill in" in finding.recommendation and "a path to block" in finding.recommendation
    # The names and the ids are data, never part of the text.
    assert not any(value in finding.description + finding.recommendation for value in (*ids.values(), "Open code"))


@integration
async def test_a_long_list_names_the_first_fifty_and_counts_them_all() -> None:
    async with _scratch("audit_long_list") as scratch:
        async with scratch.sessions() as db:
            owner = _user()
            db.add(owner)
            await db.flush()
            agent = _agent(owner, {})
            db.add(agent)
            await db.flush()
            db.add_all(
                _on(agent, "hook", name=f"Hook {n:02}", trigger_type="webhook", trigger_config={"path": f"p{n}"})
                for n in range(54)
            )
            await db.commit()
        findings = await _run(scratch.sessions, security_audit._check_assignments)
    finding = findings["assignments.webhook_without_secret"]
    assert [o.name for o in finding.objects] == [f"Hook {n:02}" for n in range(50)]
    assert finding.objects_total == 54


@integration
async def test_signed_integrations_are_a_pass_and_nothing_in_use_reports_nothing() -> None:
    async with _scratch("audit_integration_webhooks_pass") as scratch:
        assert await _run(scratch.sessions, security_audit._check_integration_webhooks) == {}
        async with scratch.sessions() as db:
            owner = _user()
            db.add(owner)
            await db.flush()
            row = Integration(
                id=uuid.uuid4(),
                user_id=owner.id,
                name="Code",
                provider="github",
                extra_config_enc=_enc({"webhook_secret": "s"}),
            )
            db.add(row)
            await db.flush()
            agent = _agent(owner, {"github": [str(row.id)]})
            db.add(agent)
            await db.flush()
            db.add(_on(agent, "github"))
            await db.commit()
        [finding] = (await _run(scratch.sessions, security_audit._check_integration_webhooks)).values()
    assert (finding.id, finding.severity) == ("integrations.integration_webhooks_verified", "pass")


@integration
@pytest.mark.parametrize("refused", [False, True])
async def test_an_active_flow_without_a_secret_is_named(monkeypatch, refused) -> None:
    monkeypatch.setattr(settings, "webhook_require_secret", refused)
    graph = {"nodes": [{"id": "t", "kind": "trigger.webhook", "config": {"path": "in"}}], "edges": []}
    async with _scratch("audit_flow_webhooks") as scratch:
        async with scratch.sessions() as db:
            owner = _user()
            db.add(owner)
            await db.flush()
            for name, status, secret, flow_graph in (
                ("Open flow", FLOW_STATUS_ACTIVE, None, graph),
                ("Signed flow", FLOW_STATUS_ACTIVE, "s", graph),
                ("Draft flow", FLOW_STATUS_DRAFT, None, graph),
                ("Plain flow", FLOW_STATUS_ACTIVE, None, {"nodes": [], "edges": []}),
            ):
                db.add(Flow(user_id=owner.id, name=name, status=status, webhook_secret=secret, graph=flow_graph))
            await db.commit()
        [finding] = (await _run(scratch.sessions, security_audit._check_flow_webhooks)).values()
    assert finding.id == "assignments.flow_webhook_without_secret"
    assert finding.severity == "info"
    assert ("long random id" in finding.description) is not refused
    assert [(o.kind, o.name) for o in finding.objects] == [("flow", "Open flow")]
    assert finding.objects[0].id and finding.objects_total == 1


@integration
async def test_active_flows_with_their_secret_are_a_pass_and_no_flow_reports_nothing() -> None:
    async with _scratch("audit_flow_webhooks_pass") as scratch:
        assert await _run(scratch.sessions, security_audit._check_flow_webhooks) == {}
        async with scratch.sessions() as db:
            owner = _user()
            db.add(owner)
            await db.flush()
            db.add(Flow(user_id=owner.id, name="Signed", status=FLOW_STATUS_ACTIVE, webhook_secret="s", graph={}))
            await db.commit()
        [finding] = (await _run(scratch.sessions, security_audit._check_flow_webhooks)).values()
    assert (finding.id, finding.severity) == ("assignments.flow_webhook_secrets_configured", "pass")


@integration
async def test_the_whole_report_carries_the_new_checks() -> None:
    async with _scratch("audit_open_webhooks_report") as scratch:
        async with scratch.sessions() as db:
            db.add(ChannelBot(name="Open Telegram", provider="telegram_bot", status="connected"))
            await db.commit()
        async with scratch.sessions() as db:
            report = await security_audit.build_security_audit_report(db)
    assert "channels.webhook_unverified" in {finding.id for finding in report.findings}


@integration
async def test_each_messaging_webhook_without_its_field_is_named() -> None:
    async with _scratch("audit_channel_webhooks") as scratch:
        async with scratch.sessions() as db:
            owner = _user()
            db.add(owner)
            await db.flush()
            for name, provider, extra, status in (
                ("Open Telegram", "telegram_bot", {}, "connected"),
                ("Signed Discord", "discord_bot", {"public_key": "ab"}, "connected"),
                ("Open Chat", "googlechat_bot", None, "connected"),
                ("Off WhatsApp", "whatsapp_bot", {}, "error"),
                ("Closed Slack", "slack_bot", {}, "connected"),
                ("Open Teams", "teams_bot", {"tenant_id": "t"}, "connected"),
            ):
                db.add(
                    ChannelBot(
                        name=name,
                        provider=provider,
                        status=status,
                        extra_config_enc=_enc(extra) if extra is not None else None,
                    )
                )
            for name, extra in (
                ("Open number", {"phone_number_id": "1"}),
                ("Signed number", {"phone_number_id": "2", "app_secret": "s"}),
                ("No number", {}),
            ):
                db.add(
                    Integration(
                        user_id=owner.id,
                        name=name,
                        provider="whatsapp",
                        status="connected",
                        extra_config_enc=_enc(extra),
                    )
                )
            await db.commit()
        [finding] = (await _run(scratch.sessions, security_audit._check_channel_bot_webhooks)).values()
    assert (finding.id, finding.severity) == ("channels.webhook_unverified", "warning")
    assert finding.title.startswith("4 messaging webhook(s)")
    assert all(o.id for o in finding.objects) and finding.objects_total == 4
    assert [(o.kind, o.name, o.field) for o in finding.objects] == [
        ("channel_bot", "Open Chat", "Project number"),
        ("channel_bot", "Open Teams", "App ID / Client ID"),
        ("channel_bot", "Open Telegram", "Webhook secret token"),
        ("integration", "Open number", "App secret"),
    ]


async def _no_views(_db, _findings) -> dict:
    return {}


@integration
async def test_the_findings_that_counted_now_name_what_they_count(monkeypatch) -> None:
    async with _scratch("audit_webhook_names") as scratch:
        async with scratch.sessions() as db:
            owner = _user()
            db.add(owner)
            await db.flush()
            workspace = Integration(id=uuid.uuid4(), user_id=owner.id, name="Workspace B", provider="slack")
            db.add(workspace)
            await db.flush()
            agent = _agent(owner, {"slack": [str(workspace.id)]})
            db.add(agent)
            await db.flush()
            db.add_all(
                [
                    _on(agent, "slack", trigger_config={"provider": "slack", "event": "new_slack_message"}),
                    _on(agent, "hook", name="Open hook", trigger_type="webhook", trigger_config={"path": "a"}),
                    _on(
                        agent,
                        "hook",
                        name="Signed hook",
                        trigger_type="webhook",
                        trigger_config={"path": "b", "webhook_secret": "s"},
                    ),
                ]
            )
            await db.commit()
            workspace_id = str(workspace.id)
        assignments = await _run(scratch.sessions, security_audit._check_assignments)
        notifications = await _run(scratch.sessions, security_audit._check_integration_notifications)
    secretless = assignments["assignments.webhook_without_secret"]
    # An address holding a random id is an info, a predictable one a warning.
    assert secretless.severity == "info" and "long random id" in secretless.description
    assert notifications["integrations.slack_integrations_unverified"].severity == "warning"
    monkeypatch.setattr(security_audit.finding_states, "finding_views", _no_views)
    for finding, overall in (
        (secretless, "healthy"),
        (notifications["integrations.slack_integrations_unverified"], "needs_attention"),
    ):
        report = await security_audit._finish_report(cast(AsyncSession, None), [finding], [], {})
        assert report.overall_score == overall
    assert [(o.kind, o.name) for o in secretless.objects] == [("assignment", "Open hook")]
    # The trigger form has no secret field: saving the trigger creates the secret.
    assert "edit its trigger and save it" in secretless.recommendation
    assert "webhook_secret" not in secretless.recommendation
    slack = notifications["integrations.slack_integrations_unverified"]
    assert [(o.kind, o.id, o.name, o.type) for o in slack.objects] == [
        ("integration", workspace_id, "Workspace B", "Slack")
    ]


@integration
async def test_an_admin_app_recorded_by_its_client_id_is_told_apart() -> None:
    async with _scratch("audit_admin_app_webhook") as scratch:
        async with scratch.sessions() as db:
            owner = _user()
            db.add(owner)
            await db.flush()
            row = Integration(
                id=uuid.uuid4(),
                user_id=owner.id,
                name="Code",
                provider="github",
                client_id_enc=encrypt_value("app"),
            )
            db.add_all(
                [
                    row,
                    OAuthDefault(
                        provider="github", client_id_enc=encrypt_value("app"), client_secret_enc=encrypt_value("s")
                    ),
                ]
            )
            await db.flush()
            # NULL, as a row created before the choice was recorded: the model defaults to False.
            await db.execute(update(Integration).values(uses_admin_oauth_credentials=None))
            agent = _agent(owner, {"github": [str(row.id)]})
            db.add(agent)
            await db.flush()
            db.add(_on(agent, "github"))
            await db.commit()
        [finding] = (await _run(scratch.sessions, security_audit._check_integration_webhooks)).values()
    [named] = finding.objects
    assert named.field is None and named.path_to_block == f"/api/hooks/integrations/{named.id}"
    assert "fill in" not in finding.recommendation


class _Redis:
    def __init__(self, values: dict[str, str | bytes]):
        self.values = values

    async def scan_iter(self, match: str, count: int):
        for key in list(self.values):
            if key.startswith(match.rstrip("*")):
                yield key

    async def mget(self, keys):
        return [self.values.get(key) for key in keys]


class _NamesDb:
    def __init__(self, names: dict[str, str]):
        self.rows = [SimpleNamespace(id=iid, name=name) for iid, name in names.items()]

    async def execute(self, *_args, **_kwargs):
        return SimpleNamespace(all=lambda: self.rows)


async def _graph_audit(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, names: dict[str, str] | None = None
) -> list[security_audit.AuditFinding]:
    async def _client():
        return redis

    monkeypatch.setattr(security_audit, "redis_client", _client)
    findings: list[security_audit.AuditFinding] = []
    db = cast(AsyncSession, _NamesDb(names or {}))
    await security_audit._check_graph_subscription_records(db, findings)
    return findings


async def test_a_graph_record_without_a_client_state_is_named(monkeypatch):
    legacy, proven = str(uuid.uuid4()), str(uuid.uuid4())
    redis = _Redis({"graph_sub:a": legacy, "graph_sub:b": legacy.encode(), "graph_sub:c": "junk", "other": legacy})
    redis.set = lambda key, value, ex: _stored(redis, key, value)
    await auth.store_graph_subscription(redis, "d", proven, "state", ttl_seconds=60)
    # What the audit names is what the endpoint accepts without a clientState.
    assert await auth.graph_notification_assignments(redis, [{"subscriptionId": sub} for sub in "abcd"]) == [
        legacy,
        legacy,
        None,
        None,
    ]
    [finding] = await _graph_audit(monkeypatch, redis, {legacy: "Mail triage"})
    assert (finding.id, finding.severity) == ("integrations.graph_subscriptions_unverified", "info")
    assert [(o.kind, o.id, o.name) for o in finding.objects] == [("assignment", legacy, "Mail triage")]
    # A deleted assignment has no page to open and no name to show.
    [finding] = await _graph_audit(monkeypatch, redis)
    assert [(o.kind, o.id, o.name) for o in finding.objects] == [("assignment", None, None)]
    assert legacy not in finding.description
    monkeypatch.setattr(settings, "integration_notifications_require_verification", True)
    assert await _graph_audit(monkeypatch, redis) == []


async def _stored(redis: _Redis, key: str, value: str) -> None:
    redis.values[key] = value


async def test_proven_graph_records_are_a_pass_and_a_silent_redis_is_said(monkeypatch):
    redis = _Redis({})
    assert await _graph_audit(monkeypatch, redis) == []
    redis.set = lambda key, value, ex: _stored(redis, key, value)
    await auth.store_graph_subscription(redis, "d", str(uuid.uuid4()), "state", ttl_seconds=60)
    [finding] = await _graph_audit(monkeypatch, redis)
    assert (finding.id, finding.severity) == ("integrations.graph_subscriptions_verified", "pass")

    class _Down:
        def scan_iter(self, **_kwargs):
            raise ConnectionError("down")

    [finding] = await _graph_audit(monkeypatch, _Down())
    assert (finding.id, finding.severity) == ("integrations.graph_subscriptions_unread", "info")


def test_which_providers_prove_their_own_deliveries():
    """The audit reads the hooks the routes run: a new one here is checked by hand to refuse an unproven delivery."""
    adapters = {provider: webhook_adapter(provider) for provider in PROVIDER_CATALOG}
    own_url = {name for name, adapter in adapters.items() if adapter.receive or adapter.gate}
    assert own_url == {
        "dealhub",
        "docusign",
        "drata",
        "jira",
        "learnworlds",
        "notion",
        "rydoo",
        "wordsmith",
        "workramp",
    }
    assert {name for name, adapter in adapters.items() if adapter.assignment_gate} == {"learnworlds"}


def test_every_check_field_has_the_name_its_form_shows():
    fields = {profile.webhook_check_field for profile in channel_profiles().values() if profile.webhook_check_field}
    fields |= {
        entry["channel_webhook_check"]["field"]
        for entry in PROVIDER_CATALOG.values()
        if "channel_webhook_check" in entry
    }
    assert fields == set(security_audit._CHANNEL_FIELD_NAMES)
