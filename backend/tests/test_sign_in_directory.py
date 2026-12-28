"""Group names at single sign-on (``services/sign_in_directory.py``): which claims are read, and how an id is named."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest

from app.api.auth_sso import _extract_saml_groups
from app.api.v1.schemas.sso import SSOConfigRequest, SSOConfigResponse
from app.core.sso_helpers import ResolvedSSOConfig
from app.models.sso_config import SSOConfig
from app.services.sign_in_directories import microsoft
from app.services.sign_in_directory import directory_group_claims, resolve_group_names

TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
SALES = "11111111-1111-4111-8111-111111111111"
SUPPORT = "22222222-2222-4222-8222-222222222222"
ENTRA_CLAIM = "http://schemas.microsoft.com/ws/2008/06/identity/claims/groups"
ADFS_CLAIM = "http://schemas.xmlsoap.org/claims/Group"


class _Db:
    """A session whose integrations are *rows*."""

    def __init__(self, *rows):
        self.rows = rows

    async def execute(self, _statement):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(self.rows)))


@pytest.fixture
def graph(monkeypatch):
    """Microsoft Graph, its answers and the requests it got."""
    state = SimpleNamespace(requests=[], token_status=200, groups_status=200)

    def _answer(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(state.token_status, json={"access_token": "app-token"})
        listed = [{"id": SALES, "displayName": "Sales"}, {"id": SUPPORT, "displayName": ""}]
        return httpx.Response(state.groups_status, json={"value": listed})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        microsoft.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(_answer), **kwargs)
    )
    return state


ENTRA_OIDC = {
    "oidc_discovery_url": f"https://login.microsoftonline.com/{TENANT}/v2.0/.well-known/openid-configuration",
    "oidc_client_id": "client",
    "oidc_client_secret": "secret",
}


@pytest.mark.parametrize(
    ("attributes", "groups"),
    [
        ({ENTRA_CLAIM: [" Sales ", ""], ADFS_CLAIM: ["Other"], "groups": ["Third"]}, ["Sales"]),
        ({ADFS_CLAIM: ["Other"], "groups": ["Third"]}, ["Other"]),
        ({"groups": ["Third"], "group": ["Fourth"]}, ["Third"]),
        ({"group": ["Fourth"], "memberOf": ["Fifth"]}, ["Fourth"]),
        ({"memberOf": ["Fifth"]}, ["Fifth"]),
        ({"another": ["Sixth"]}, []),
    ],
)
def test_the_group_claims_are_read_in_order(attributes, groups):
    assert _extract_saml_groups(attributes) == groups


def test_the_directory_claims_are_the_ones_read_first():
    assert directory_group_claims() == (ENTRA_CLAIM,)


async def test_group_ids_are_named_with_the_sign_in_application(graph):
    names = await resolve_group_names([SALES, "Already named", SUPPORT], ResolvedSSOConfig(**ENTRA_OIDC), _Db())

    assert names == {SALES: "Sales"}
    token, groups = graph.requests
    assert str(token.url) == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    assert unquote(token.content.decode()) == (
        "grant_type=client_credentials&client_id=client&client_secret=secret&scope=https://graph.microsoft.com/.default"
    )
    assert groups.headers["authorization"] == "Bearer app-token"
    assert unquote(str(groups.url)).replace("+", " ") == (
        f"https://graph.microsoft.com/v1.0/groups?$filter=id in ('{SALES}','{SUPPORT}')&$select=id,displayName&$top=15"
    )


@pytest.mark.parametrize(
    ("values", "fields"),
    [
        (["Sales", "Support"], ENTRA_OIDC),
        ([], ENTRA_OIDC),
        # Another identity provider, and no integration to borrow credentials from.
        ([SALES], {**ENTRA_OIDC, "oidc_discovery_url": "https://corp.okta.example/.well-known/openid-configuration"}),
        ([SALES], {}),
    ],
)
async def test_nothing_is_asked_without_an_id_or_a_credential(graph, values, fields):
    assert await resolve_group_names(values, ResolvedSSOConfig(**fields), _Db()) == {}
    assert graph.requests == []


@pytest.mark.parametrize(("token_status", "groups_status", "requests"), [(401, 200, 1), (200, 403, 2)])
async def test_a_refusal_leaves_the_groups_as_they_were_sent(graph, token_status, groups_status, requests):
    graph.token_status, graph.groups_status = token_status, groups_status
    assert await resolve_group_names([SALES], ResolvedSSOConfig(**ENTRA_OIDC), _Db()) == {}
    assert len(graph.requests) == requests


def test_the_sign_in_button_keeps_its_default_name():
    assert SSOConfigRequest().oidc_display_name == "Microsoft"
    assert SSOConfigResponse().oidc_display_name == "Microsoft"
    assert ResolvedSSOConfig().oidc_display_name == "Microsoft"
    assert SSOConfig.__table__.c.oidc_display_name.default.arg == "Microsoft"
