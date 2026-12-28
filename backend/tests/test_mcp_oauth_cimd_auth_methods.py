"""The token endpoint auth methods of a client metadata document (#7216).

A client may prefer ``private_key_jwt`` and still list ``none``: it signs in here
as a public client, with PKCE and without its keys being fetched. The document is
the one ChatGPT publishes; the sign-in runs over HTTP, from the consent page to a
refreshed token, with self-registration off.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import mcp_oauth
from app.core.config import settings
from app.core.database import get_db
from app.services import mcp_client_access, mcp_oauth_clients
from app.services.mcp_oauth_clients import ClientMetadataError, validate_metadata_document

#: ``https://chatgpt.com/oauth/client.json`` as published on 28 December 2026.
CHATGPT_DOCUMENT: dict[str, Any] = {
    "client_id": "https://chatgpt.com/oauth/client.json",
    "client_uri": "https://chatgpt.com/",
    "client_ip_ranges_uri": "https://openai.com/chatgpt-connectors-oauth.json",
    "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
    "client_name": "ChatGPT",
    "logo_uri": "https://persistent.oaistatic.com/sonic/misc/openai-logo.png",
    "token_endpoint_auth_method": "private_key_jwt",
    "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
    "grant_types": ["authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:jwt-bearer"],
    "response_types": ["code"],
    "token_endpoint_auth_signing_alg": "RS256",
    "jwks_uri": "https://chatgpt.com/oauth/jwks.json",
}
#: The form its documentation gives for a server that returns no ``iss``.
CHATGPT_CALLBACK_DOCUMENT: dict[str, Any] = {
    **CHATGPT_DOCUMENT,
    "client_id": "https://chatgpt.com/oauth/cb_0123456789/client.json",
    "redirect_uris": ["https://chatgpt.com/connector/oauth/cb_0123456789"],
}

_ISSUER = "https://xtm.example"
_VERIFIER = "v" * 64
_USER_ID = str(uuid.UUID(int=1))
#: What a client using ``private_key_jwt`` would send; no key here ever signed it.
_ASSERTION = {
    "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
    "client_assertion": "eyJhbGciOiJSUzI1NiJ9.e30.bm90LWEtc2lnbmF0dXJl",
}


def _with(**overrides: Any) -> dict[str, Any]:
    return {**CHATGPT_DOCUMENT, **overrides}


def _without(document: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {key: value for key, value in document.items() if key not in keys}


# ── What a document may say ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "document",
    [
        CHATGPT_DOCUMENT,
        CHATGPT_CALLBACK_DOCUMENT,
        _without(CHATGPT_DOCUMENT, "token_endpoint_auth_method"),
        _with(token_endpoint_auth_methods_supported=["none"]),
        # The preference alone, or neither field, as before.
        _without(_with(token_endpoint_auth_method="none"), "token_endpoint_auth_methods_supported"),
        _with(token_endpoint_auth_method="none", token_endpoint_auth_methods_supported=["private_key_jwt"]),
        _without(CHATGPT_DOCUMENT, "token_endpoint_auth_method", "token_endpoint_auth_methods_supported"),
    ],
    ids=[
        "chatgpt",
        "chatgpt-callback",
        "list-only",
        "list-of-none",
        "preference-only",
        "preference-outside-the-list",
        "neither-field",
    ],
)
def test_a_document_that_can_use_none_describes_a_public_client(document: dict[str, Any]) -> None:
    client_id = document["client_id"]
    client = mcp_oauth_clients._transient_client(client_id, validate_metadata_document(client_id, document))
    assert client.redirect_uris == document["redirect_uris"]
    assert client.token_endpoint_auth_method == "none"
    assert client.client_secret_hash is None
    # The JWT bearer grant it also lists is not granted.
    assert client.grant_types == ["authorization_code", "refresh_token"]


@pytest.mark.parametrize(
    "document",
    [
        _with(token_endpoint_auth_methods_supported=["private_key_jwt"]),
        _with(token_endpoint_auth_methods_supported=["client_secret_post", "private_key_jwt"]),
        _with(token_endpoint_auth_methods_supported=[]),
        _without(CHATGPT_DOCUMENT, "token_endpoint_auth_methods_supported"),
        # The list says what the client can use: no preference does not make it public.
        _without(_with(token_endpoint_auth_methods_supported=["private_key_jwt"]), "token_endpoint_auth_method"),
    ],
    ids=["private-key-only", "no-none", "empty-list", "preference-only", "list-without-preference"],
)
def test_a_document_that_cannot_use_none_is_refused(document: dict[str, Any]) -> None:
    with pytest.raises(ClientMetadataError) as refused:
        validate_metadata_document(document["client_id"], document)
    assert "auth method none" in refused.value.reason


@pytest.mark.parametrize("supported", ["none", None, {"none": True}, ["none", 1], ["none", None], [["none"]], True])
@pytest.mark.parametrize("preferred", ["none", "private_key_jwt"])
def test_a_malformed_list_of_methods_is_refused_whatever_the_preference(supported: Any, preferred: str) -> None:
    document = _with(token_endpoint_auth_method=preferred, token_endpoint_auth_methods_supported=supported)
    with pytest.raises(ClientMetadataError) as refused:
        validate_metadata_document(document["client_id"], document)
    assert "list of strings" in refused.value.reason


# ── The sign-in ──────────────────────────────────────────────────────────────


class _Redis:
    """The strings and hashes the authorization server keeps."""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    async def get(self, key: str) -> str | None:
        return self.strings.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.strings[key] = value

    async def delete(self, key: str) -> None:
        self.strings.pop(key, None)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hset(self, key: str, field: str, value: str) -> None:
        self.hashes.setdefault(key, {})[field] = value

    async def expire(self, key: str, seconds: int) -> None:
        return None


class _NoRowsDB:
    """No registered client: a document client is never a row."""

    async def execute(self, _statement: Any) -> Any:
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    async def commit(self) -> None:
        return None


@pytest.fixture
def documents(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The documents served, by URL, and every URL fetched."""
    served = {document["client_id"]: document for document in (CHATGPT_DOCUMENT, CHATGPT_CALLBACK_DOCUMENT)}
    fetched: list[str] = []
    redis = _Redis()

    async def _fetch(client_id: str) -> tuple[object, str | None]:
        fetched.append(client_id)
        return served[client_id], None

    async def _redis_client() -> _Redis:
        return redis

    async def _no_op(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _person(*_args: Any) -> Any:
        return SimpleNamespace(id=_USER_ID, email="person@example.com", full_name="A Person")

    async def _branding(_db: Any) -> Any:
        return SimpleNamespace(name="XTM One")

    for module in (mcp_oauth, mcp_oauth_clients, mcp_client_access):
        monkeypatch.setattr(module, "redis_client", _redis_client)
    for module in (mcp_oauth, mcp_oauth_clients):
        monkeypatch.setattr(module, "enforce_rate_limit", _no_op)
    monkeypatch.setattr(mcp_oauth_clients, "_fetch", _fetch)
    monkeypatch.setattr(mcp_oauth, "log_audit", _no_op)
    monkeypatch.setattr(mcp_oauth, "get_branding", _branding)
    monkeypatch.setattr(mcp_oauth, "_resolve_session_user", _person)
    monkeypatch.setattr(mcp_oauth, "_base_url", lambda: _ISSUER)
    monkeypatch.setattr(settings, "mcp_cimd_enabled", True)
    monkeypatch.setattr(settings, "mcp_dcr_enabled", False)
    return SimpleNamespace(served=served, fetched=fetched)


@pytest.fixture
async def client(documents: SimpleNamespace) -> AsyncIterator[httpx.AsyncClient]:
    async def _session() -> Any:
        yield _NoRowsDB()

    server = FastAPI()
    server.include_router(mcp_oauth.router, prefix="/mcp/oauth")
    server.include_router(mcp_oauth.well_known_router, prefix="/.well-known")
    server.dependency_overrides[get_db] = _session
    async with httpx.AsyncClient(transport=httpx.ASGITransport(server), base_url=_ISSUER) as http:
        yield http


def _authorization(document: dict[str, Any], **overrides: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": document["client_id"],
        "redirect_uri": document["redirect_uris"][0],
        "code_challenge": mcp_oauth._hash_code_verifier(_VERIFIER),
        "code_challenge_method": "S256",
        "state": "s",
        "resource": f"{_ISSUER}/mcp/global",
        **overrides,
    }


async def _granted_code(client: httpx.AsyncClient, document: dict[str, Any]) -> str:
    """The code the person's consent sends back to the client."""
    granted = await client.post("/mcp/oauth/authorize/session", json=_authorization(document))
    assert granted.status_code == 200, granted.text
    target = urlsplit(granted.json()["redirect_url"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == document["redirect_uris"][0]
    answer = parse_qs(target.query)
    # RFC 9207, which decides which of its two documents ChatGPT presents.
    assert answer["iss"] == [_ISSUER] and answer["state"] == ["s"]
    return str(answer["code"][0])


def _exchange(document: dict[str, Any], code: str, **overrides: str) -> dict[str, str]:
    return {
        "grant_type": "authorization_code",
        "client_id": document["client_id"],
        "redirect_uri": document["redirect_uris"][0],
        "code": code,
        "code_verifier": _VERIFIER,
        **overrides,
    }


async def test_the_server_offers_none_and_names_its_issuer_while_registration_is_off(client: httpx.AsyncClient) -> None:
    metadata = (await client.get("/.well-known/oauth-authorization-server")).json()
    offered = set(metadata["token_endpoint_auth_methods_supported"])
    # The method a client picks is one both sides list.
    assert offered & set(CHATGPT_DOCUMENT["token_endpoint_auth_methods_supported"]) == {"none"}
    assert metadata["authorization_response_iss_parameter_supported"] is True
    assert metadata["client_id_metadata_document_supported"] is True
    assert "registration_endpoint" not in metadata


@pytest.mark.parametrize("document", [CHATGPT_DOCUMENT, CHATGPT_CALLBACK_DOCUMENT], ids=["stable", "callback"])
async def test_it_signs_in_and_refreshes_with_pkce_and_no_key(
    client: httpx.AsyncClient, documents: SimpleNamespace, document: dict[str, Any]
) -> None:
    consent = await client.get("/mcp/oauth/authorize", params=_authorization(document))
    assert consent.status_code == 200
    assert "<strong>chatgpt.com</strong> wants to access" in consent.text

    code = await _granted_code(client, document)
    token = await client.post("/mcp/oauth/token", data=_exchange(document, code))
    assert token.status_code == 200, token.text
    assert token.json()["access_token"]

    refresh = {"grant_type": "refresh_token", "client_id": document["client_id"]}
    first = token.json()["refresh_token"]
    refreshed = await client.post("/mcp/oauth/token", data={**refresh, "refresh_token": first})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["access_token"] and refreshed.json()["refresh_token"] != first
    # Rotated: the first one is spent.
    replayed = await client.post("/mcp/oauth/token", data={**refresh, "refresh_token": first})
    assert replayed.json()["error"] == "invalid_grant"

    # The document, once; never its jwks_uri.
    assert documents.fetched == [document["client_id"]]


async def test_pkce_s256_stays_required(client: httpx.AsyncClient) -> None:
    plain = await client.get(
        "/mcp/oauth/authorize", params=_authorization(CHATGPT_DOCUMENT, code_challenge_method="plain")
    )
    assert plain.status_code == 400
    without = _authorization(CHATGPT_DOCUMENT)
    del without["code_challenge"]
    assert (await client.get("/mcp/oauth/authorize", params=without)).status_code == 422
    assert (await client.post("/mcp/oauth/authorize/session", json=without)).status_code == 400


async def test_a_client_assertion_proves_nothing(client: httpx.AsyncClient, documents: SimpleNamespace) -> None:
    """Not read, so never verified: neither the code, its PKCE verifier nor the
    ``client_id`` can be left out for it, and it opens no other grant."""
    code = await _granted_code(client, CHATGPT_DOCUMENT)
    wrong = await client.post(
        "/mcp/oauth/token", data={**_exchange(CHATGPT_DOCUMENT, code, code_verifier="w" * 64), **_ASSERTION}
    )
    assert (wrong.status_code, wrong.json()["error"]) == (400, "invalid_grant")

    code = await _granted_code(client, CHATGPT_DOCUMENT)
    for missing in ("code_verifier", "client_id"):
        body = {**_without(_exchange(CHATGPT_DOCUMENT, code), missing), **_ASSERTION}
        refused = await client.post("/mcp/oauth/token", data=body)
        assert (refused.status_code, refused.json()["error"]) == (400, "invalid_request")

    bearer = {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "client_id": CHATGPT_DOCUMENT["client_id"],
        "assertion": _ASSERTION["client_assertion"],
    }
    refused = await client.post("/mcp/oauth/token", data={**bearer, **_ASSERTION})
    assert (refused.status_code, refused.json()["error"]) == (400, "unsupported_grant_type")

    # Sent beside a code and its verifier, it is ignored: PKCE is the proof.
    token = await client.post("/mcp/oauth/token", data={**_exchange(CHATGPT_DOCUMENT, code), **_ASSERTION})
    assert token.status_code == 200, token.text
    assert documents.fetched == [CHATGPT_DOCUMENT["client_id"]]


async def test_a_client_assertion_does_not_stand_for_a_registered_clients_secret() -> None:
    row = SimpleNamespace(client_id="mcp-confidential", client_secret_hash="$2b$04$not-the-hash-of-anything")

    class _DB:
        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(scalar_one_or_none=lambda: row)

    refused = await mcp_oauth._authenticate_token_client(cast(AsyncSession, _DB()), row.client_id, dict(_ASSERTION))
    assert refused is not None and refused.status_code == 401


async def test_a_document_that_supports_neither_method_never_reaches_the_consent_page(
    client: httpx.AsyncClient, documents: SimpleNamespace
) -> None:
    client_id = CHATGPT_DOCUMENT["client_id"]
    documents.served[client_id] = _with(token_endpoint_auth_methods_supported=["private_key_jwt"])
    refused = await client.get("/mcp/oauth/authorize", params=_authorization(CHATGPT_DOCUMENT))
    assert refused.status_code == 400
    assert refused.json()["detail"] == mcp_oauth_clients.CLIENT_METADATA_REFUSED
