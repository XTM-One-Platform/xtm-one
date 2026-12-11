"""The Filigran Flow app integration (#4684): catalog-declared device sign-in and the tools."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.integrations import app_device_sign_in, oauth_device
from app.integrations.oauth_device import STATUS_CONNECTED, STATUS_PENDING
from app.integrations.providers import flow
from app.tools.base import CallableToolExecutor


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key, value, ex=None):
        self.store[key] = value

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0

    async def getdel(self, key):
        return self.store.pop(key, None)

    async def ttl(self, key):
        return 600 if key in self.store else -2


@pytest.fixture
def redis(monkeypatch):
    fake = _FakeRedis()

    async def client():
        return fake

    monkeypatch.setattr(oauth_device, "redis_client", client)
    return fake


def test_catalog_declares_the_flow_device_sign_in():
    entry = PROVIDER_CATALOG["flow"]
    assert entry["auth_type"] == "oauth"
    assert entry["fields"] == []
    declared = app_device_sign_in.device_sign_in_of("flow")
    assert declared is not None and declared["code_path"] == "/api/v1/device/code"
    assert app_device_sign_in.device_sign_in_of("github") is None
    assert app_device_sign_in.device_sign_in_urls("flow", {}) == (
        "https://flow.internal.filigran.io/api/v1/device/code",
        "https://flow.internal.filigran.io/api/v1/device/token",
    )
    assert app_device_sign_in.device_sign_in_urls("flow", {"base_url": "https://flow.test/ "}) == (
        "https://flow.test/api/v1/device/code",
        "https://flow.test/api/v1/device/token",
    )


@pytest.mark.asyncio
async def test_app_device_sign_in_posts_json_and_reads_expires_at(redis, monkeypatch):
    sent: list[tuple[str, dict[str, Any]]] = []
    expires_at = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    answers = iter(
        [
            httpx.Response(
                200,
                json={
                    "device_code": "dc-1",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://flow.test/device",
                    "expires_in": 600,
                    "interval": 5,
                },
            ),
            httpx.Response(400, json={"error": "authorization_pending"}),
            httpx.Response(200, json={"access_token": "tok", "token_type": "Bearer", "expires_at": expires_at}),
        ]
    )

    async def fake_post(url: str, body: dict[str, str], endpoint: str) -> httpx.Response:
        sent.append((url, body))
        resp = next(answers)
        resp.request = httpx.Request("POST", url)
        return resp

    monkeypatch.setattr(oauth_device, "_post_json", fake_post)
    clock = [1000.0]
    monkeypatch.setattr(oauth_device.time, "time", lambda: clock[0])

    started = await oauth_device.start_app_device_authorization(
        user_id="u1",
        integration_id="i1",
        code_url="https://flow.test/api/v1/device/code",
        token_url="https://flow.test/api/v1/device/token",
        client_name="XTM One",
    )
    assert started.user_code == "ABCD-EFGH"
    assert sent[0] == ("https://flow.test/api/v1/device/code", {"client_name": "XTM One"})
    state = json.loads(redis.store[f"oauth_device:{started.flow_id}"])
    assert state["kind"] == "app" and state["device_code"] == "dc-1"

    clock[0] += 10
    pending = await oauth_device.poll_device_authorization(
        started.flow_id,
        user_id="u1",
        integration_id="i1",
        token_url="https://flow.test/api/v1/device/token",
        client_id="",
        client_secret="",
    )
    assert pending.status == STATUS_PENDING
    assert sent[1] == ("https://flow.test/api/v1/device/token", {"device_code": "dc-1"})

    clock[0] += 10
    done = await oauth_device.poll_device_authorization(
        started.flow_id,
        user_id="u1",
        integration_id="i1",
        token_url="https://flow.test/api/v1/device/token",
        client_id="",
        client_secret="",
    )
    assert done.status == STATUS_CONNECTED
    assert done.tokens["access_token"] == "tok"
    assert 29 * 86400 < done.tokens["expires_in"] <= 30 * 86400


@pytest.mark.asyncio
async def test_app_device_poll_is_refused_for_another_user(redis, monkeypatch):
    async def fake_post(url, body, endpoint):
        resp = httpx.Response(
            200, json={"device_code": "dc", "user_code": "C", "verification_uri": "https://flow.test/d"}
        )
        resp.request = httpx.Request("POST", url)
        return resp

    monkeypatch.setattr(oauth_device, "_post_json", fake_post)
    started = await oauth_device.start_app_device_authorization(
        user_id="u1",
        integration_id="i1",
        code_url="https://flow.test/c",
        token_url="https://flow.test/t",
        client_name="x",
    )
    other = await oauth_device.poll_device_authorization(
        started.flow_id,
        user_id="u2",
        integration_id="i1",
        token_url="https://flow.test/t",
        client_id="",
        client_secret="",
    )
    assert other.status != STATUS_CONNECTED


def test_split_token_defaults_the_base_url():
    assert flow.split_token("||tok") == (flow.FLOW_APP_URL, "tok")
    assert flow.split_token("https://flow.test/||tok") == ("https://flow.test", "tok")
    assert flow.split_token("tok") == (flow.FLOW_APP_URL, "tok")


def _tools(monkeypatch, answers: dict[tuple[str, str], Any]):
    calls: list[tuple[str, str, Any]] = []

    async def fake_call(base, secret, method, path, action, body=None):
        assert secret == "tok"
        calls.append((method, path, body))
        for (m, prefix), value in answers.items():
            if m == method and path.startswith(prefix):
                return value, None
        return {}, None

    monkeypatch.setattr(flow, "flow_call", fake_call)
    executor = CallableToolExecutor()
    defs = flow.build_tools("https://flow.test||tok", executor)
    return {d.name: d for d in defs}, executor, calls


def test_no_token_no_tools():
    assert flow.build_tools("||", CallableToolExecutor()) == []


@pytest.mark.asyncio
async def test_tools_read_and_write_as_the_signed_in_person(monkeypatch):
    team = [{"id": "p2", "email": "ann@x.test", "display_name": "Ann Lee"}]
    defs, executor, calls = _tools(monkeypatch, {("GET", "/api/v1/me/reports"): team})
    assert defs["list_flow_time"].read_only and not defs["log_flow_time"].read_only

    out = await executor._handlers["log_flow_time"](share=50, day="2026-12-10", document="prd-0034")
    assert calls[-1] == ("POST", "/api/v1/time", {"day": "2026-12-10", "share": 50, "document_id": "PRD-0034"})
    assert "Error" not in out

    refused = await executor._handlers["log_flow_time"](share=50, document="PRD-1", category="ops")
    assert refused.startswith("Error: time goes to a document or a category")

    await executor._handlers["review_flow_month"](person="ann", month="2026-11", action="validate")
    assert calls[-1] == ("POST", "/api/v1/people/p2/months/2026-11/validate", {})

    needs_note = await executor._handlers["review_flow_month"](person="ann", month="2026-11", action="reopen")
    assert needs_note.startswith("Error: reopening")

    bad_month = await executor._handlers["get_flow_month"](month="2026-13")
    assert bad_month.startswith("Error: month")


@pytest.mark.asyncio
async def test_an_unreachable_flow_app_is_a_400_naming_the_url_never_a_502(monkeypatch, redis):
    """UX round 1 B2 on #4693: a 502 reads as XTM One down in the frontend."""
    from fastapi import status

    from app.api.v1.integration_openapi import _app_sign_in_error

    async def refuse(url, allow_private=False):
        raise ValueError("Cannot resolve hostname: flow.test")

    monkeypatch.setattr(oauth_device, "validate_outbound_url_async", refuse)
    with pytest.raises(oauth_device.EndpointUnreachableError) as caught:
        await oauth_device.start_app_device_authorization(
            user_id="u1",
            integration_id="i1",
            code_url="https://flow.test/api/v1/device/code",
            token_url="https://flow.test/api/v1/device/token",
            client_name="XTM One",
        )
    error = _app_sign_in_error(caught.value, "flow", "https://flow.test/api/v1/device/code", "/api/v1/device/code")
    assert error.status_code == status.HTTP_400_BAD_REQUEST
    assert error.detail == "Filigran Flow did not answer on https://flow.test: check the Base URL."

    refused = _app_sign_in_error(
        oauth_device.TokenGrantError("the device sign-in endpoint answered HTTP 403"),
        "flow",
        "https://flow.test/api/v1/device/code",
        "/api/v1/device/code",
    )
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert refused.detail == "Filigran Flow refused the sign-in: the device sign-in endpoint answered HTTP 403."


def test_the_catalog_item_says_flow_signs_in_with_a_code():
    """UX round 1 B1 on #4693: the screens hide the client ID and secret on it."""
    from app.api.v1.schemas.integration import ProviderCatalogItem

    assert ProviderCatalogItem.model_fields["device_sign_in"].default is False
    assert isinstance(PROVIDER_CATALOG["flow"].get("device_sign_in"), dict)
    assert not isinstance(PROVIDER_CATALOG["github"].get("device_sign_in"), dict)
