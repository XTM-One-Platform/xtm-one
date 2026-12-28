"""LinkedIn's webhook validation is answered for LinkedIn, in the format it documents, and nothing else.

https://learn.microsoft.com/linkedin/shared/api-guide/webhook-validation: the
``challengeCode`` is a type-4 UUID. Both GET routes are called over HTTP; the
OAuth default is a fake row.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.api.v1 import integration_notifications, webhooks
from app.core.security import is_linkedin_challenge_code, verify_linkedin_signature

SECRET = "client-secret-of-the-test"
#: The example of LinkedIn's documentation.
CODE = "890e4665-4dfe-4ab1-b689-ed553bceeed0"
PROVIDER_URL = "/api/hooks/providers/linkedin"
NOTIFICATION_URL = "/api/v1/integrations/notifications/linkedin"
EVENT = json.dumps({"type": "ORGANIZATION_SOCIAL_ACTION_NOTIFICATIONS", "notifications": []}).encode()

OTHER_TEXTS = {
    "word": "abc",
    "json": EVENT.decode(),
    "prefixed-json": "hmacsha256=" + EVENT.decode(),
    "prefixed-code": "hmacsha256=" + CODE,
    "three-segments": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0",
    "over-long": "a" * 5000,
    "code-and-more": CODE + "0",
    "code-and-newline": CODE + "\n",
    "code-cut": CODE[:-1],
    "no-dashes": CODE.replace("-", ""),
    "braces": "{" + CODE + "}",
    "other-variant": "890e4665-4dfe-4ab1-c689-ed553bceeed0",
    "non-ascii-digit": CODE[:-1] + "\u0660",
    **{f"version-{n}": f"890e4665-4dfe-{n}ab1-b689-ed553bceeed0" for n in (1, 3, 5, 7)},
}


def _hmac(text: bytes) -> str:
    return hmac.new(SECRET.encode(), text, hashlib.sha256).hexdigest()


class _Session:
    """``async_session()`` answering the OAuth default lookup with *row*, counted in *reads*."""

    def __init__(self, row: SimpleNamespace, reads: list[int]) -> None:
        self._row, self._reads = row, reads

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
        self._reads.append(1)
        return SimpleNamespace(scalar_one_or_none=lambda: self._row)


@pytest.fixture
def routes(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The two routers over HTTP, any provider holding an OAuth default with a client secret."""
    reads: list[int] = []
    row = SimpleNamespace(id=uuid.uuid4(), client_secret_enc="enc")
    for module in (webhooks, integration_notifications):
        monkeypatch.setattr(module, "async_session", lambda: _Session(row, reads))
    monkeypatch.setattr("app.core.security.decrypt_stored_value", lambda _enc: SECRET)
    # The provider route is served while the platform has an OAuth default.
    served = webhooks._ProviderRouting(
        oauth_default_exists=True, extra_config_enc=None, client_secret_enc="enc", has_agents=False, matchers=()
    )
    monkeypatch.setattr(webhooks, "_get_provider_routing", AsyncMock(return_value=served))
    app = FastAPI()
    app.include_router(webhooks.router, prefix="/api/hooks")
    app.include_router(integration_notifications.notification_router, prefix="/api/v1/integrations")
    return SimpleNamespace(client=TestClient(app), reads=reads, row=row)


@pytest.mark.parametrize("url", [PROVIDER_URL, NOTIFICATION_URL])
@pytest.mark.parametrize("code", [CODE, CODE.upper()], ids=["documented", "upper-case"])
def test_a_documented_code_is_answered(routes: SimpleNamespace, url: str, code: str) -> None:
    response = routes.client.get(url, params={"challengeCode": code})
    assert response.status_code == 200
    assert response.json() == {"challengeCode": code, "challengeResponse": _hmac(code.encode())}


@pytest.mark.parametrize("url", [PROVIDER_URL, NOTIFICATION_URL])
@pytest.mark.parametrize("text", list(OTHER_TEXTS.values()), ids=list(OTHER_TEXTS))
def test_any_other_text_is_a_400_and_the_secret_is_not_read(routes: SimpleNamespace, url: str, text: str) -> None:
    response = routes.client.get(url, params={"challengeCode": text})
    assert (response.status_code, response.json()) == (400, {"detail": "Not a webhook validation challenge"})
    assert routes.reads == []


def test_another_provider_has_no_challenge(routes: SimpleNamespace) -> None:
    response = routes.client.get("/api/hooks/providers/github", params={"challengeCode": CODE})
    assert (response.status_code, response.json()) == (400, {"detail": "Not a webhook validation challenge"})
    assert routes.reads == []


@pytest.mark.parametrize("url", [PROVIDER_URL, NOTIFICATION_URL, "/api/hooks/providers/github"])
def test_a_get_without_a_code_answers_as_before(routes: SimpleNamespace, url: str) -> None:
    response = routes.client.get(url)
    assert (response.status_code, response.json()) == (
        200,
        {"status": "ok", "message": "No challenge code provided"},
    )


def test_a_code_is_the_body_of_no_delivery() -> None:
    for code in (CODE, CODE.upper()):
        body = code.encode()
        assert is_linkedin_challenge_code(code)
        for signature in (_hmac(body), "hmacsha256=" + _hmac(body), _hmac(b"hmacsha256=" + body)):
            assert verify_linkedin_signature(body, SECRET, signature) is False
    # Both forms of a signed event keep verifying.
    assert verify_linkedin_signature(EVENT, SECRET, _hmac(b"hmacsha256=" + EVENT)) is True
    assert verify_linkedin_signature(EVENT, SECRET, "hmacsha256=" + _hmac(EVENT)) is True


def test_the_notification_route_takes_a_signed_event_only(routes: SimpleNamespace) -> None:
    signed = routes.client.post(
        NOTIFICATION_URL, content=EVENT, headers={"X-LI-Signature": _hmac(b"hmacsha256=" + EVENT)}
    )
    assert (signed.status_code, signed.json()) == (200, {"status": "ok", "triggered": 0})

    answer = routes.client.get(NOTIFICATION_URL, params={"challengeCode": CODE}).json()["challengeResponse"]
    for body in (CODE.encode(), EVENT):
        for signature in (answer, "hmacsha256=" + answer):
            refused = routes.client.post(NOTIFICATION_URL, content=body, headers={"X-LI-Signature": signature})
            assert refused.status_code == 401


def test_the_notification_route_without_a_secret_takes_an_event_as_before(routes: SimpleNamespace) -> None:
    routes.row.client_secret_enc = None
    response = routes.client.post(NOTIFICATION_URL, content=EVENT)
    assert (response.status_code, response.json()) == (200, {"status": "ok", "triggered": 0})


def _delivery(signature: str | None) -> Request:
    headers = [(b"x-li-signature", signature.encode())] if signature else []
    return Request({"type": "http", "method": "POST", "path": PROVIDER_URL, "headers": headers})


async def test_the_provider_gate_takes_a_signed_event_only(routes: SimpleNamespace) -> None:
    async def _gate(body: bytes, secret_enc: str | None, signature: str | None) -> None:
        await webhooks._verify_provider_signatures(body, "linkedin", None, secret_enc, _delivery(signature))

    await _gate(EVENT, "enc", _hmac(b"hmacsha256=" + EVENT))
    # Without a stored secret there is nothing to verify, as before.
    await _gate(EVENT, None, None)
    for signature in (_hmac(CODE.encode()), "hmacsha256=" + _hmac(CODE.encode())):
        with pytest.raises(HTTPException) as refused:
            await _gate(CODE.encode(), "enc", signature)
        assert refused.value.status_code == 401
