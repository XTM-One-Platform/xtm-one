"""Carta provider: credential, client-credentials bearer, the operation table, pagination, the write gate.

The Carta API is replayed from answers shaped like the public API reference
(Issuer API v1alpha1, client credentials guide) through an httpx
MockTransport: no network.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator
from typing import Any, cast
from urllib.parse import parse_qs

import httpx
import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG, build_dummy_token
from app.integrations import http as http_mod
from app.integrations.providers import carta
from app.integrations.providers.carta import _client, _tools
from app.integrations.providers.carta._client import build_carta_token, parse_carta_token
from app.services.integration_read_only import integration_tool_access, withhold_write_tools
from app.services.integration_tools import PROVIDER_TOOLS
from app.tools.base import CallableToolExecutor, ToolDefinition

TOKEN = build_carta_token("production", "cid", "", "secret-1")

ISSUERS = {"issuers": [{"id": "42", "legalName": "Acme SAS"}], "nextPageToken": ""}
CAP_TABLE = {"capitalizationTable": {"summary": {"fullyDilutedShares": {"value": "1000000"}}}}
STAKEHOLDERS_P1 = {
    "stakeholders": [{"id": "s-1", "fullName": "Kate", "taxId": "123-45-6789", "bankAccountNumber": "0532013000"}],
    "nextPageToken": "tok-2",
}


class _Recorder:
    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []
        self.logins: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/o/access_token/":
            self.logins.append(request)
            return httpx.Response(
                200,
                json={
                    "access_token": f"bearer-{len(self.logins)}",
                    "expires_in": "3600",
                    "scope": "read_issuer_info read_issuer_securities",
                    "token_type": "Bearer",
                },
            )
        self.requests.append(request)
        answer = self.routes.get(f"{request.method} {request.url.path}", self.routes.get(request.url.path))
        if isinstance(answer, list) and answer and isinstance(answer[0], httpx.Response):
            first: httpx.Response = answer.pop(0)
            return first
        if isinstance(answer, httpx.Response):
            return answer
        if answer is None:
            return httpx.Response(404, json={"code": 5, "message": "not found"})
        return httpx.Response(200, json=answer)


@pytest.fixture
def carta_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[dict[str, object]], _Recorder]]:
    http_mod._APP_TOKEN_CACHE.clear()

    def _install(routes: dict[str, object]) -> _Recorder:
        recorder = _Recorder(routes)
        transport = httpx.MockTransport(recorder)

        def _http(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs.pop("transport", None)
            return httpx.AsyncClient(*args, transport=transport, **kwargs)

        monkeypatch.setattr(_client, "egress_client", _http)
        return recorder

    yield _install
    http_mod._APP_TOKEN_CACHE.clear()


def _tools_for(token: str = TOKEN) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    executor = CallableToolExecutor()
    return carta.build_tools(token, executor), executor


async def _call(executor: CallableToolExecutor, name: str, **kwargs: Any) -> Any:
    handler = executor.handler(name)
    assert handler is not None, name
    return await handler(**kwargs)


# --- credential ----------------------------------------------------------------


def test_token_round_trip_keeps_a_secret_with_separators_and_defaults() -> None:
    creds = parse_carta_token(build_carta_token("", " cid ", "", "s||ecret"))
    assert (creds.environment, creds.client_id, creds.client_secret) == ("production", "cid", "s||ecret")
    assert creds.scopes == carta.DEFAULT_SCOPES


def test_token_from_config_reads_environment_client_id_and_scopes() -> None:
    creds = parse_carta_token(
        _client.token_from_config("sec", {"client_id": "abc", "environment": "playground", "scopes": "a,b"})
    )
    assert (creds.client_id, creds.client_secret, creds.scopes) == ("abc", "sec", "a b")
    assert creds.api_base == "https://api.playground.carta.team/v1alpha1"
    assert creds.token_url == "https://login.playground.carta.team/o/access_token/"


def test_an_unknown_environment_falls_back_to_production() -> None:
    assert parse_carta_token(build_carta_token("mars", "c", "", "s")).environment == "production"


async def test_a_missing_part_is_named_at_call_time(carta_api: Any) -> None:
    rec = carta_api({})
    _, executor = _tools_for(build_carta_token("production", "", "", "sec"))
    out = await _call(executor, "list_carta_issuers")
    assert "client ID" in out and "Error" in out
    assert rec.logins == [] and rec.requests == []


# --- bearer --------------------------------------------------------------------


async def test_client_credentials_grant_with_basic_auth_and_the_bearer_is_cached(carta_api: Any) -> None:
    rec = carta_api({"/v1alpha1/issuers": ISSUERS})
    _, executor = _tools_for()
    await _call(executor, "list_carta_issuers")
    await _call(executor, "list_carta_issuers")
    assert len(rec.logins) == 1
    login = rec.logins[0]
    assert login.url.host == "login.app.carta.com"
    assert login.headers["Authorization"] == "Basic " + base64.b64encode(b"cid:secret-1").decode()
    form = parse_qs(login.content.decode())
    assert form["grant_type"] == ["CLIENT_CREDENTIALS"]
    assert form["scope"] == [carta.DEFAULT_SCOPES]
    assert "secret-1" not in login.content.decode()
    assert all(r.headers["Authorization"] == "Bearer bearer-1" for r in rec.requests)
    assert all(r.url.host == "api.carta.com" for r in rec.requests)


def test_the_bearer_lifetime_reads_the_string_expires_in() -> None:
    assert _client._lifetime("3600") == 3540
    assert _client._lifetime(None) == 3540
    assert _client._lifetime("10") == 30


async def test_a_401_mints_a_new_bearer_once(carta_api: Any) -> None:
    rec = carta_api(
        {"/v1alpha1/issuers": [httpx.Response(401, json={"message": "expired"}), httpx.Response(200, json=ISSUERS)]}
    )
    _, executor = _tools_for()
    out = await _call(executor, "list_carta_issuers")
    assert "Acme SAS" in out
    assert len(rec.logins) == 2
    assert rec.requests[-1].headers["Authorization"] == "Bearer bearer-2"


async def test_a_refused_sign_in_never_echoes_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    http_mod._APP_TOKEN_CACHE.clear()
    transport = httpx.MockTransport(lambda request: httpx.Response(401, json={"error": "invalid_client"}))

    def _http(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return httpx.AsyncClient(*args, transport=transport, **kwargs)

    monkeypatch.setattr(_client, "egress_client", _http)
    ok, message = await carta.validate_connection(TOKEN)
    assert ok is False
    assert "secret-1" not in message
    http_mod._APP_TOKEN_CACHE.clear()


async def test_validate_connection_lists_the_issuers(carta_api: Any) -> None:
    carta_api({"/v1alpha1/issuers": ISSUERS})
    ok, message = await carta.validate_connection(TOKEN)
    assert ok is True
    assert "Acme SAS" in message


# --- the operation table ----------------------------------------------------------


def test_every_operation_is_a_tool_with_a_unique_name() -> None:
    defs, _ = _tools_for()
    names = [d.name for d in defs]
    assert len(names) == len(set(names)) == len(carta.operations())
    assert all("carta" in n for n in names)


def test_read_or_write_follows_the_http_method() -> None:
    defs, _ = _tools_for()
    by_name = {d.name: d for d in defs}
    for op in carta.operations():
        tool = by_name[op.name]
        expected = "read" if op.method == "GET" else "write"
        assert integration_tool_access(op.name) == expected, op.name
        assert tool.always_ask is (expected == "write"), op.name


def test_a_read_only_binding_withholds_every_write() -> None:
    defs, executor = _tools_for()
    kept = withhold_write_tools(defs, executor, integration_label="Carta")
    writes = {op.name for op in carta.operations() if op.method != "GET"}
    assert writes == {"create_carta_draft_option_grant"}
    assert writes.isdisjoint({d.name for d in kept})


def test_holder_level_reads_are_labelled_people_data() -> None:
    defs, _ = _tools_for()
    by_name = {d.name: d.description for d in defs}
    assert "People data" in by_name["list_carta_stakeholders"]
    assert "People data" in by_name["list_carta_option_grants"]
    assert "People data" not in by_name["get_carta_capitalization_table"]
    assert "People data" not in by_name["list_carta_share_classes"]


def test_path_parameters_are_required_snake_case_arguments() -> None:
    defs, _ = _tools_for()
    for tool in defs:
        props = tool.input_schema["properties"]
        assert all(name == name.lower() for name in props), tool.name
        if "issuer_id" in props:
            assert "issuer_id" in tool.input_schema["required"], tool.name


# --- calls ---------------------------------------------------------------------------


async def test_pagination_and_sanitising_on_stakeholders(carta_api: Any) -> None:
    rec = carta_api({"/v1alpha1/issuers/42/stakeholders": STAKEHOLDERS_P1})
    _, executor = _tools_for()
    out = await _call(executor, "list_carta_stakeholders", issuer_id="42", page_size=50, page_token="tok-1")
    query = parse_qs(rec.requests[0].url.query.decode())
    assert query == {"pageSize": ["50"], "pageToken": ["tok-1"]}
    assert "page_token=tok-2" in out
    assert "123-45-6789" not in out and "[redacted]" in out
    assert "0532013000" not in out and "****3000" in out


async def test_as_of_date_and_the_cap_table(carta_api: Any) -> None:
    rec = carta_api({"/v1alpha1/issuers/42/capitalizationTable": CAP_TABLE})
    _, executor = _tools_for()
    out = await _call(executor, "get_carta_capitalization_table", issuer_id="42", as_of_date="2026-12-01")
    assert parse_qs(rec.requests[0].url.query.decode()) == {"asOfDate": ["2026-12-01"]}
    assert "1000000" in out


async def test_transactions_require_their_security_type(carta_api: Any) -> None:
    rec = carta_api({})
    _, executor = _tools_for()
    out = await _call(executor, "list_carta_transactions", issuer_id="42")
    assert out == "Error: type is required."
    assert rec.requests == []


async def test_a_path_parameter_is_encoded(carta_api: Any) -> None:
    rec = carta_api({"GET /v1alpha1/issuers/a%2Fb": {"id": "a/b"}})
    _, executor = _tools_for()
    await _call(executor, "get_carta_issuer", issuer_id="a/b")
    assert rec.requests[0].url.raw_path == b"/v1alpha1/issuers/a%2Fb"


async def test_the_draft_option_grant_write_sends_its_body_and_is_not_retried(carta_api: Any) -> None:
    path = "/v1alpha1/issuers/42/draftOptionGrantSets/set-1/draftOptionGrants"
    rec = carta_api({f"POST {path}": httpx.Response(503, json={"message": "busy"})})
    _, executor = _tools_for()
    out = await _call(
        executor,
        "create_carta_draft_option_grant",
        issuer_id="42",
        draft_option_grant_set_id="set-1",
        draft_option_grant={"quantity": "100"},
    )
    assert "Error" in out
    assert len(rec.requests) == 1
    assert rec.requests[0].content == b'{"quantity":"100"}'


def test_catalog_entry_and_dispatcher() -> None:
    entry = cast(dict[str, Any], PROVIDER_CATALOG["carta"])
    assert set(entry["extra_fields"]) == {"client_id", "environment", "scopes"}
    assert entry["fields"] == ["api_key"]
    assert PROVIDER_TOOLS["carta"] is carta.build_tools
    assert parse_carta_token(build_dummy_token("carta")).missing() == []


def test_sanitize_redacts_secrets() -> None:
    assert _tools.sanitize({"access_token": "t", "nested": [{"clientSecret": "s"}]}) == {
        "access_token": "[redacted]",
        "nested": [{"clientSecret": "[redacted]"}],
    }
