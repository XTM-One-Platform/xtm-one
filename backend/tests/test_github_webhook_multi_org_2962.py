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

"""#2962: one GitHub integration holds a webhook per organization or repository.

A second organization is added with the integration's secret kept; the same organization twice is
refused; the list reads each webhook's last delivery on GitHub without failing on a hook GitHub lost;
removing one leaves the others.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.api.v1 import integration_github_webhooks as webhooks


class _GitHub:
    """GitHub's hooks API: a new hook id per POST, deliveries per hook id, 204 on DELETE."""

    def __init__(self, calls: list, deliveries: dict[int, object]):
        self._calls = calls
        self._deliveries = deliveries
        self._next = 10

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, json=None, headers=None):
        self._calls.append(("POST", url, json))
        self._next += 1
        hook_id = self._next
        return SimpleNamespace(status_code=201, json=lambda: {"id": hook_id}, text="")

    async def get(self, url, params=None, headers=None):
        self._calls.append(("GET", url, params))
        hook_id = int(url.rsplit("/hooks/", 1)[1].split("/", 1)[0])
        answer = self._deliveries.get(hook_id, 404)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return SimpleNamespace(status_code=answer, json=lambda: {}, text="")
        return SimpleNamespace(status_code=200, json=lambda: answer, text="")

    async def delete(self, url, headers=None):
        self._calls.append(("DELETE", url, None))
        return SimpleNamespace(status_code=204, text="")


@pytest.fixture
def github(monkeypatch):
    def setup(extra: dict, deliveries: dict[int, object] | None = None):
        integration = SimpleNamespace(
            id="int-1", name="GitHub", provider="github", access_token_enc="enc", extra_config_enc=json.dumps(extra)
        )
        calls: list = []
        client = _GitHub(calls, deliveries or {})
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
        monkeypatch.setattr(webhooks, "egress_client", lambda **_k: client)
        monkeypatch.setattr(webhooks, "log_audit", AsyncMock())
        monkeypatch.setattr(
            webhooks, "_unsigned_receivers", AsyncMock(return_value={"managed_webhooks": 0, "assignment_triggers": 0})
        )
        return integration, calls

    return setup


def _user():
    return SimpleNamespace(id="u-1", is_admin=True)


def _db():
    return SimpleNamespace(flush=AsyncMock(), commit=AsyncMock())


def _org(login: str):
    return webhooks.CreateGitHubWebhookRequest(
        repo=login, org=True, ensure_secret=True, events=["dependabot_alert", "code_scanning_alert"]
    )


async def _create(body):
    return await webhooks.create_github_webhook(
        integration_id="int-1", body=body, request=SimpleNamespace(), user=_user(), db=_db()
    )


async def test_a_second_organization_is_added_with_the_same_secret(github):
    integration, calls = github({})

    await _create(_org("acme"))
    secret = json.loads(integration.extra_config_enc)["webhook_secret"]
    await _create(_org("acme-labs"))

    stored = json.loads(integration.extra_config_enc)
    assert stored["webhook_secret"] == secret
    assert [h["repo"] for h in stored["managed_webhooks"]] == ["acme", "acme-labs"]
    posts = [c for c in calls if c[0] == "POST"]
    assert [p[1] for p in posts] == [
        f"{webhooks.GITHUB_API}/orgs/acme/hooks",
        f"{webhooks.GITHUB_API}/orgs/acme-labs/hooks",
    ]
    assert {p[2]["config"]["secret"] for p in posts} == {secret}
    assert {p[2]["config"]["url"] for p in posts} == {webhooks._webhook_url("int-1", None)}


async def test_the_same_organization_twice_is_refused_before_github(github):
    hook = {
        "hook_id": 3,
        "repo": "acme",
        "org": True,
        "events": [],
        "target": "integration",
        "webhook_url": "u",
        "created_at": "t",
    }
    integration, calls = github({"webhook_secret": "kept", "managed_webhooks": [hook]})

    with pytest.raises(HTTPException) as exc:
        await _create(_org("ACME"))

    assert exc.value.status_code == 409
    assert calls == []
    # A repository of that organization is another target.
    await _create(webhooks.CreateGitHubWebhookRequest(repo="acme/app", ensure_secret=True))
    assert len(json.loads(integration.extra_config_enc)["managed_webhooks"]) == 2


def _hook(hook_id: int, repo: str, org: bool) -> dict:
    return {
        "hook_id": hook_id,
        "repo": repo,
        "org": org,
        "events": ["dependabot_alert"],
        "target": "integration",
        "webhook_url": "u",
        "created_at": "t",
    }


async def test_the_list_reads_each_last_delivery_and_never_fails_on_github(github):
    hooks = [_hook(1, "acme", True), _hook(2, "acme-labs/app", False), _hook(3, "gone", True), _hook(4, "flaky", True)]
    _integration, calls = github(
        {"managed_webhooks": hooks},
        deliveries={
            1: [{"delivered_at": "2026-11-29T06:00:00Z", "status_code": 202}],
            2: [],
            3: 404,
            4: httpx.ConnectError("down"),
        },
    )

    listed = await webhooks.list_github_webhooks(integration_id="int-1", with_status=True, user=_user(), db=_db())

    by_id = {h.hook_id: h for h in listed.webhooks}
    assert (by_id[1].github_state, by_id[1].last_delivery_at, by_id[1].last_delivery_code) == (
        "ok",
        "2026-11-29T06:00:00Z",
        202,
    )
    assert (by_id[2].github_state, by_id[2].last_delivery_at) == ("ok", None)
    assert by_id[3].github_state == "missing"
    assert by_id[4].github_state == "unreadable"
    urls = sorted(c[1] for c in calls if c[0] == "GET")
    assert f"{webhooks.GITHUB_API}/orgs/acme/hooks/1/deliveries" in urls
    assert f"{webhooks.GITHUB_API}/repos/acme-labs/app/hooks/2/deliveries" in urls


async def test_the_list_without_status_reads_nothing_on_github(github):
    _integration, calls = github({"managed_webhooks": [_hook(1, "acme", True)]})

    listed = await webhooks.list_github_webhooks(integration_id="int-1", with_status=False, user=_user(), db=_db())

    assert [h.repo for h in listed.webhooks] == ["acme"]
    assert listed.webhooks[0].github_state is None
    assert calls == []


async def test_removing_one_organization_keeps_the_others_and_the_secret(github):
    integration, calls = github(
        {"webhook_secret": "kept", "managed_webhooks": [_hook(1, "acme", True), _hook(2, "acme-labs", True)]}
    )

    await webhooks.delete_github_webhook(
        integration_id="int-1", hook_id=1, request=SimpleNamespace(), user=_user(), db=_db()
    )

    stored = json.loads(integration.extra_config_enc)
    assert [h["repo"] for h in stored["managed_webhooks"]] == ["acme-labs"]
    assert stored["webhook_secret"] == "kept"
    assert calls == [("DELETE", f"{webhooks.GITHUB_API}/orgs/acme/hooks/1", None)]
