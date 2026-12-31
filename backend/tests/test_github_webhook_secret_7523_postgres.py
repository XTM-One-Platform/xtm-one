# SPDX-License-Identifier: Apache-2.0

"""#7523 on PostgreSQL: a new webhook secret reaches the webhooks XTM One made on GitHub, each with its own result."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api.deps import AfterCommit
from app.api.v1 import integration_github_webhooks as webhooks
from app.api.v1.integrations import update_integration
from app.api.v1.schemas.integration import UpdateIntegrationRequest
from app.core.security import decrypt_json, encrypt_value
from app.models.audit_log import AuditLog
from app.models.integration import Integration
from app.models.user import User
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

OLD, NEW, MASK = "old-secret", "new-secret", "********"
ORG, REPO = 11, 12


def _hook(hook_id: int, repo: str, *, org: bool, **more: Any) -> dict[str, Any]:
    return {
        "hook_id": hook_id,
        "repo": repo,
        "org": org,
        "events": ["dependabot_alert"],
        "target": "integration",
        "webhook_url": "https://one.example.test/api/hooks/integrations/x",
        "created_at": "2026-12-01T00:00:00+00:00",
        **more,
    }


def _config(row: Integration) -> dict[str, Any]:
    found = decrypt_json(row.extra_config_enc)
    assert isinstance(found, dict)
    return found


def _details(audit: AuditLog) -> dict[str, Any]:
    assert audit.details is not None
    return audit.details


class _World:
    """One GitHub integration with an organization webhook and a repository webhook fed to an assignment."""

    def __init__(self, db: ScratchDatabase) -> None:
        self.db = db
        self.admin = uuid.uuid4()
        self.integration = uuid.uuid4()
        self.requests: list[httpx.Request] = []
        self.answer: Callable[[httpx.Request], httpx.Response] = lambda _request: httpx.Response(200, json={})

    async def stored(self) -> dict[str, Any]:
        async with self.db.sessions() as session:
            row = await session.get(Integration, self.integration)
            assert row is not None
            return _config(row)

    async def hooks(self) -> dict[int, dict[str, Any]]:
        return {h["hook_id"]: h for h in (await self.stored())["managed_webhooks"]}

    async def save(self, **extra: Any) -> str:
        """The edit of the integration page, then what follows its commit; the answer as sent to the browser."""
        after_commit = AfterCommit()
        async with self.db.sessions() as session:
            answer = await update_integration(
                str(self.integration),
                UpdateIntegrationRequest(extra_config=extra),
                request=None,  # type: ignore[arg-type]
                user=await self.user(session),
                db=session,
                after_commit=after_commit,
            )
            text: str = answer.model_dump_json()
        await after_commit.run()
        return text

    async def user(self, session: Any) -> User:
        found: User | None = await session.get(User, self.admin)
        assert found is not None
        return found

    async def audits(self) -> list[AuditLog]:
        async with self.db.sessions() as session:
            rows = await session.execute(select(AuditLog).where(AuditLog.summary.like("Sent the webhook secret%")))
            return list(rows.scalars())


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    async with scratch_database("ghsecret", tables=ALL_TABLES, extensions=("vector",)) as db:
        found = _World(db)
        extra = {
            "webhook_secret": OLD,
            "managed_webhooks": [
                _hook(ORG, "acme", org=True),
                _hook(REPO, "acme-labs/app", org=False, target="assignment", assignment_id=str(uuid.uuid4())),
            ],
        }
        async with db.sessions() as session:
            session.add(User(id=found.admin, email="a@example.test", full_name="A", hashed_password="x", role="admin"))
            await session.flush()
            session.add(
                Integration(
                    id=found.integration,
                    provider="github",
                    name="GitHub",
                    status="connected",
                    auth_type="api_key",
                    user_id=found.admin,
                    api_key_enc=encrypt_value("ghp_lab"),
                    extra_config_enc=encrypt_value(json.dumps(extra)),
                )
            )
            await session.commit()

        def handle(request: httpx.Request) -> httpx.Response:
            found.requests.append(request)
            return found.answer(request)

        monkeypatch.setattr(
            webhooks, "egress_client", lambda **_k: httpx.AsyncClient(transport=httpx.MockTransport(handle))
        )
        yield found


async def test_a_new_secret_updates_every_webhook_and_nothing_else(world: _World) -> None:
    before = await world.hooks()

    answer = await world.save(webhook_secret=NEW)

    assert sorted((r.method, r.url.path) for r in world.requests) == [
        ("PATCH", f"/orgs/acme/hooks/{ORG}/config"),
        ("PATCH", f"/repos/acme-labs/app/hooks/{REPO}/config"),
    ]
    assert [json.loads(r.content) for r in world.requests] == [{"secret": NEW}] * 2, "the secret alone is sent"
    after = await world.hooks()
    assert {h["secret_state"] for h in after.values()} == {"sent"}
    kept = ("events", "webhook_url", "target", "repo", "org", "assignment_id")
    assert all({k: after[i].get(k) for k in kept} == {k: h.get(k) for k in kept} for i, h in before.items())
    (audit,) = await world.audits()
    assert sorted(_details(audit)["updated"]) == ["acme", "acme-labs/app"] and _details(audit)["failed"] == []
    assert NEW not in answer and NEW not in f"{audit.summary}{audit.details}{after}"


async def test_one_webhook_github_refuses_keeps_its_reason_and_is_sent_again(world: _World) -> None:
    def refuse_the_org(request: httpx.Request) -> httpx.Response:
        if "/orgs/" in request.url.path:
            return httpx.Response(403, json={"message": f"Must have admin rights, not {NEW}"})
        return httpx.Response(200, json={})

    world.answer = refuse_the_org
    await world.save(webhook_secret=NEW)

    hooks = await world.hooks()
    assert (hooks[REPO]["secret_state"], hooks[ORG]["secret_state"]) == ("sent", "failed")
    assert (hooks[ORG]["secret_error"], hooks[ORG]["secret_detail"]) == ("forbidden", "Must have admin rights, not ***")
    (audit,) = await world.audits()
    assert _details(audit)["failed"] == [{"repo": "acme", "reason": "forbidden"}]

    world.answer = lambda _request: httpx.Response(200, json={})
    world.requests.clear()
    async with world.db.sessions() as session:
        sent = await webhooks.send_github_webhook_secret(
            str(world.integration),
            ORG,
            request=None,  # type: ignore[arg-type]
            user=await world.user(session),
            db=session,
        )
    assert (sent.secret_state, sent.secret_error, sent.secret_detail) == ("sent", None, None)
    assert [r.url.path for r in world.requests] == [f"/orgs/acme/hooks/{ORG}/config"], "the other one is left alone"
    assert json.loads(world.requests[0].content) == {"secret": NEW}, "nobody typed it again"


async def test_the_same_secret_and_another_setting_ask_github_nothing(world: _World) -> None:
    await world.save(webhook_secret=MASK, site="acme")
    await world.save(webhook_secret=OLD)
    await world.save(site="acme-labs")

    assert world.requests == [] and (await world.stored())["webhook_secret"] == OLD
    assert all("secret_state" not in h for h in (await world.hooks()).values())


async def test_an_older_page_does_not_take_back_the_results(world: _World) -> None:
    older = list((await world.hooks()).values())
    await world.save(webhook_secret=NEW)
    world.requests.clear()

    await world.save(site="acme", managed_webhooks=older)

    assert world.requests == [] and (await world.stored())["site"] == "acme"
    assert {h["secret_state"] for h in (await world.hooks()).values()} == {"sent"}


async def test_a_cleared_secret_is_not_sent(world: _World) -> None:
    await world.save(webhook_secret=None)

    assert world.requests == [] and "webhook_secret" not in await world.stored()
    async with world.db.sessions() as session:
        with pytest.raises(HTTPException) as refused:
            await webhooks.send_github_webhook_secret(
                str(world.integration),
                ORG,
                request=None,  # type: ignore[arg-type]
                user=await world.user(session),
                db=session,
            )
    assert refused.value.status_code == 409


async def test_a_vault_reference_is_resolved_before_it_is_sent(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    reference = "vault://corp/hooks/gh#secret"

    async def reveal(_entity: object, _column: str) -> dict[str, str]:
        return {"webhook_secret": "from-the-vault"}

    async with world.db.sessions() as session:
        row = await session.get(Integration, world.integration)
        assert row is not None
        row.extra_config_enc = encrypt_value(json.dumps({**await world.stored(), "webhook_secret": reference}))
        await session.commit()
    monkeypatch.setattr(webhooks, "reveal_json_field", reveal)
    await webhooks.send_webhook_secret(world.integration, world.admin)

    assert {json.loads(r.content)["secret"] for r in world.requests} == {"from-the-vault"}
    assert "from-the-vault" not in json.dumps(await world.stored())

    async def closed(_entity: object, _column: str) -> dict[str, str]:
        raise RuntimeError("the vault is sealed")

    monkeypatch.setattr(webhooks, "reveal_json_field", closed)
    world.requests.clear()
    await webhooks.send_webhook_secret(world.integration, world.admin)
    assert world.requests == [] and {h["secret_error"] for h in (await world.hooks()).values()} == {"unreadable"}


async def test_what_stops_between_the_two_sides_still_shows(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    after_commit = AfterCommit()
    async with world.db.sessions() as session:
        await update_integration(
            str(world.integration),
            UpdateIntegrationRequest(extra_config={"webhook_secret": NEW}),
            request=None,  # type: ignore[arg-type]
            user=await world.user(session),
            db=session,
            after_commit=after_commit,
        )
    assert {h["secret_state"] for h in (await world.hooks()).values()} == {"pending"}, "stored before GitHub is asked"

    async def slow(_client: object, _token: str, _secret: str, hook: dict[str, Any]) -> tuple[str, str]:
        if hook["hook_id"] == ORG:
            await asyncio.sleep(30)
        return "", ""

    monkeypatch.setattr(webhooks, "_send_one", slow)
    monkeypatch.setattr(webhooks, "_SECRET_BUDGET_SECONDS", 0.2)
    await after_commit.run()
    hooks = await world.hooks()
    assert (hooks[ORG]["secret_error"], hooks[REPO]["secret_state"]) == ("no_answer", "sent")


async def test_a_secret_replaced_while_it_is_sent_is_sent_again(world: _World) -> None:
    async def replace() -> None:
        async with world.db.sessions() as session:
            row = await session.get(Integration, world.integration)
            assert row is not None
            row.extra_config_enc = encrypt_value(json.dumps({**_config(row), "webhook_secret": "last"}))
            await session.commit()

    sent: list[str] = []

    async def send_all(_client: object, _token: str, secret: str, hooks: list[dict[str, Any]]) -> dict[int, Any]:
        sent.append(secret)
        if len(sent) == 1:
            await replace()
        return {h["hook_id"]: ("", "") for h in hooks}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(webhooks, "_send_all", send_all)
        await webhooks.send_webhook_secret(world.integration, world.admin, None, ORG)

    assert sent == [OLD, "last"], "the last one saved is the last one sent"
    assert {h["secret_state"] for h in (await world.hooks()).values()} == {"sent"}, "and to every webhook"


async def test_a_reader_cannot_send_it(world: _World) -> None:
    async with world.db.sessions() as session:
        reader = User(id=uuid.uuid4(), email="r@example.test", full_name="R", hashed_password="x", role="user")
        row = await session.get(Integration, world.integration)
        assert row is not None
        row.is_company_managed = True
        session.add(reader)
        await session.commit()
        with pytest.raises(HTTPException) as refused:
            await webhooks.send_github_webhook_secret(
                str(world.integration),
                ORG,
                request=None,  # type: ignore[arg-type]
                user=reader,
                db=session,
            )
    assert refused.value.status_code == 403 and world.requests == []
