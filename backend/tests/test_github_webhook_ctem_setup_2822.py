# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#2822: the CTEM source drawer sets a GitHub webhook up in place.

An organization webhook goes to ``/orgs/{org}/hooks``; ``ensure_secret`` generates the
integration's webhook secret when it has none and stores it in the encrypted config, never
in the answer; a ping asks GitHub for a test delivery; a hand-made webhook gets its secret
generated once, and a second generation is refused.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1 import integration_github_webhooks as webhooks


class _GitHub:
    def __init__(self, calls: list[tuple[str, str, dict | None]], status: int = 201):
        self._calls = calls
        self._status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, json=None, headers=None):
        self._calls.append(("POST", url, json))
        return SimpleNamespace(status_code=self._status, json=lambda: {"id": 7}, text="")

    async def delete(self, url, headers=None):
        self._calls.append(("DELETE", url, None))
        return SimpleNamespace(status_code=204, text="")


def _integration(extra: dict):
    return SimpleNamespace(
        id="int-1",
        name="GitHub",
        provider="github",
        access_token_enc="enc-token",
        extra_config_enc=json.dumps(extra),
    )


@pytest.fixture
def github(monkeypatch):
    def setup(extra: dict, status: int = 201):
        integration = _integration(extra)
        calls: list[tuple[str, str, dict | None]] = []
        monkeypatch.setattr(webhooks, "get_user_group_ids", AsyncMock(return_value=[]))
        monkeypatch.setattr(webhooks, "get_user_integration", AsyncMock(return_value=integration))
        monkeypatch.setattr(webhooks, "require_oauth_credentials_usable", lambda *_a, **_k: None)
        monkeypatch.setattr(webhooks, "decrypt_value", lambda value: f"plain:{value}")
        monkeypatch.setattr(webhooks, "decrypt_json", lambda value: json.loads(value) if value else {})
        monkeypatch.setattr(webhooks, "encrypt_value", lambda value: value)
        monkeypatch.setattr(
            webhooks, "reveal_json_field", AsyncMock(side_effect=lambda obj, _f: json.loads(obj.extra_config_enc))
        )
        monkeypatch.setattr(webhooks, "integration_egress_route", AsyncMock(return_value=None))
        monkeypatch.setattr(webhooks, "egress_client", lambda **_k: _GitHub(calls, status))
        monkeypatch.setattr(webhooks, "log_audit", AsyncMock())
        monkeypatch.setattr(
            webhooks,
            "_unsigned_receivers",
            AsyncMock(return_value={"managed_webhooks": 0, "assignment_triggers": 0}),
        )
        return integration, calls

    return setup


def _user():
    return SimpleNamespace(id="u-1", is_admin=True)


def _db():
    return SimpleNamespace(flush=AsyncMock(), commit=AsyncMock())


async def test_an_organization_webhook_goes_to_the_org_hooks_with_a_generated_secret(github):
    integration, calls = github({})

    managed = await webhooks.create_github_webhook(
        integration_id="int-1",
        body=webhooks.CreateGitHubWebhookRequest(
            repo="acme", org=True, ensure_secret=True, events=["dependabot_alert", "code_scanning_alert"]
        ),
        request=SimpleNamespace(),
        user=_user(),
        db=_db(),
    )

    verb, url, payload = calls[0]
    assert (verb, url) == ("POST", f"{webhooks.GITHUB_API}/orgs/acme/hooks")
    stored = json.loads(integration.extra_config_enc)
    assert len(stored["webhook_secret"]) == 64
    assert payload["config"]["secret"] == stored["webhook_secret"]
    assert payload["events"] == ["dependabot_alert", "code_scanning_alert"]
    assert managed.org is True
    assert "webhook_secret" not in managed.model_dump()
    assert stored["managed_webhooks"][0]["org"] is True


async def test_an_existing_secret_is_kept(github):
    integration, calls = github({"webhook_secret": "kept"})

    await webhooks.create_github_webhook(
        integration_id="int-1",
        body=webhooks.CreateGitHubWebhookRequest(repo="acme/app", ensure_secret=True),
        request=SimpleNamespace(),
        user=_user(),
        db=_db(),
    )

    assert calls[0][1] == f"{webhooks.GITHUB_API}/repos/acme/app/hooks"
    assert calls[0][2]["config"]["secret"] == "kept"
    assert json.loads(integration.extra_config_enc)["webhook_secret"] == "kept"


async def test_an_organization_webhook_needs_a_login_alone(github):
    github({})

    with pytest.raises(HTTPException) as exc:
        await webhooks.create_github_webhook(
            integration_id="int-1",
            body=webhooks.CreateGitHubWebhookRequest(repo="acme/app", org=True),
            request=SimpleNamespace(),
            user=_user(),
            db=_db(),
        )
    assert exc.value.status_code == 400


async def test_a_ping_reaches_the_org_hook(github):
    hook = {"hook_id": 7, "repo": "acme", "org": True, "events": [], "target": "integration"}
    _integration_row, calls = github({"managed_webhooks": [hook]}, status=204)

    await webhooks.ping_github_webhook(integration_id="int-1", hook_id=7, user=_user(), db=_db())

    assert calls == [("POST", f"{webhooks.GITHUB_API}/orgs/acme/hooks/7/pings", None)]


async def test_signing_an_integration_with_unsigned_receivers_is_refused_without_confirmation(github, monkeypatch):
    """#2854: a secret would stop the unsigned deliveries it already gets; nothing is stored or created."""
    integration, calls = github({"managed_webhooks": [{"hook_id": 3, "repo": "acme/app"}]})
    monkeypatch.setattr(
        webhooks, "_unsigned_receivers", AsyncMock(return_value={"managed_webhooks": 1, "assignment_triggers": 2})
    )
    before = integration.extra_config_enc

    with pytest.raises(HTTPException) as exc:
        await webhooks.create_github_webhook(
            integration_id="int-1",
            body=webhooks.CreateGitHubWebhookRequest(repo="acme", org=True, ensure_secret=True),
            request=SimpleNamespace(),
            user=_user(),
            db=_db(),
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == webhooks.UNSIGNED_IMPACT_CODE
    assert (exc.value.detail["managed_webhooks"], exc.value.detail["assignment_triggers"]) == (1, 2)
    assert calls == []
    assert integration.extra_config_enc == before
    assert "webhook_secret" not in json.loads(integration.extra_config_enc)


async def test_a_confirmed_signing_stores_the_secret_and_names_the_impact(github, monkeypatch):
    integration, calls = github({})
    monkeypatch.setattr(
        webhooks, "_unsigned_receivers", AsyncMock(return_value={"managed_webhooks": 0, "assignment_triggers": 1})
    )

    await webhooks.create_github_webhook(
        integration_id="int-1",
        body=webhooks.CreateGitHubWebhookRequest(
            repo="acme", org=True, ensure_secret=True, confirm_unsigned_impact=True
        ),
        request=SimpleNamespace(),
        user=_user(),
        db=_db(),
    )

    stored = json.loads(integration.extra_config_enc)
    assert calls[0][2]["config"]["secret"] == stored["webhook_secret"]
    audit = webhooks.log_audit.await_args.kwargs
    assert "1 assignment trigger(s)" in audit["summary"]
    assert audit["details"]["unsigned_receivers"] == {"managed_webhooks": 0, "assignment_triggers": 1}


async def test_an_existing_secret_needs_no_confirmation(github, monkeypatch):
    _integration_row, calls = github({"webhook_secret": "kept"})
    receivers = AsyncMock(return_value={"managed_webhooks": 4, "assignment_triggers": 4})
    monkeypatch.setattr(webhooks, "_unsigned_receivers", receivers)

    await webhooks.create_github_webhook(
        integration_id="int-1",
        body=webhooks.CreateGitHubWebhookRequest(repo="acme/app", ensure_secret=True),
        request=SimpleNamespace(),
        user=_user(),
        db=_db(),
    )

    receivers.assert_not_awaited()
    assert calls[0][2]["config"]["secret"] == "kept"


async def test_a_secret_is_generated_once(github):
    integration, _calls = github({})

    answer = await webhooks.generate_github_webhook_secret(
        integration_id="int-1", request=SimpleNamespace(), user=_user(), db=_db()
    )

    assert json.loads(integration.extra_config_enc)["webhook_secret"] == answer.webhook_secret
    with pytest.raises(HTTPException) as exc:
        await webhooks.generate_github_webhook_secret(
            integration_id="int-1", request=SimpleNamespace(), user=_user(), db=_db()
        )
    assert exc.value.status_code == 409
