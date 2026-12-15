"""Zscaler integration (#3929): ZIA and ZPA read and write tools on recorded fixtures.

Every Zscaler call goes through ``safe_request`` (monkeypatched with a router
answering recorded payloads, shapes from the Zscaler OneAPI reference and the
cassettes of the Zscaler Python SDK) and the token through
``request_zscaler_token`` (monkeypatched), so no network is touched and no
tenant is needed.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.api.v1.integration_catalog import (PROVIDER_CATALOG,
                                            build_dummy_token,
                                            build_provider_tools)
from app.integrations import http as integration_http
from app.integrations.providers import zscaler
from app.services.integration_tools import PROVIDER_TOOLS
from app.tools.base import CallableToolExecutor, ToolCall

_TOKEN = "acme||||72058304855015424||client-recorded||secret-recorded"
_ZPA = "/zpa/mgmtconfig/v1/admin/customers/72058304855015424"

CATEGORY = {
    "id": "CUSTOM_01",
    "configuredName": "Blocked by CTEM",
    "superCategory": "USER_DEFINED",
    "customCategory": True,
    "urls": ["bad.example.com", "evil.example.net"],
    "keywords": ["phish"],
    "description": "Destinations a CTEM case asked to block.",
}
URL_RULE = {
    "id": 101,
    "order": 1,
    "name": "Block CTEM destinations",
    "action": "BLOCK",
    "state": "ENABLED",
    "urlCategories": ["CUSTOM_01"],
    "groups": [{"id": 7, "name": "Engineering"}],
}
SEGMENT = {
    "id": "216196257331291924",
    "name": "Finance ERP",
    "enabled": True,
    "segmentGroupName": "Finance",
    "domainNames": ["erp.acme.internal"],
    "tcpPortRanges": ["443", "443"],
    "serverGroups": [{"id": "1", "name": "ERP servers"}],
    "doubleEncrypt": False,
    "healthReporting": "ON_ACCESS",
    "bypassType": "NEVER",
}


class _Resp:
    def __init__(self, payload: Any):
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


class _Router:
    """A fake ``safe_request``: answers by method and path, records every call."""

    def __init__(self, routes: dict[tuple[str, str], Any] | None = None, error: str | None = None):
        self.routes = routes or {}
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _client, method, url, _provider, action, **kwargs):
        self.calls.append({"method": method, "url": url, "action": action, **kwargs})
        if self.error:
            return None, self.error
        path = url.split("zsapi.net", 1)[1]
        return _Resp(self.routes.get((method, path))), None


@pytest.fixture(autouse=True)
def _fresh_token_cache():
    integration_http._APP_TOKEN_CACHE.clear()
    yield
    integration_http._APP_TOKEN_CACHE.clear()


def _build(monkeypatch, router: _Router, token: str = _TOKEN, logins: list | None = None) -> CallableToolExecutor:
    async def _login(vanity, cloud, client_id, client_secret):
        if logins is not None:
            logins.append((vanity, cloud, client_id, client_secret))
        return "bearer-recorded", 3000, ""

    monkeypatch.setattr(zscaler, "safe_request", router)
    monkeypatch.setattr(zscaler, "request_zscaler_token", _login)
    executor = CallableToolExecutor()
    zscaler.build_tools(token, executor)
    return executor


async def _run(executor: CallableToolExecutor, name: str, **arguments: Any):
    return await executor.execute_tool(ToolCall(id="c", name=name, arguments=arguments))


# --- Registration and catalog -------------------------------------------------

READ_TOOLS = {
    "get_zscaler_activation_status",
    "list_zscaler_url_categories",
    "get_zscaler_url_category",
    "lookup_zscaler_url_categories",
    "list_zscaler_url_filtering_rules",
    "list_zscaler_firewall_rules",
    "get_zscaler_url_lists",
    "list_zscaler_locations",
    "list_zscaler_app_segments",
    "get_zscaler_app_segment",
    "list_zscaler_segment_groups",
    "list_zscaler_access_policy_rules",
    "list_zscaler_app_connectors",
}
WRITE_TOOLS = {
    "update_zscaler_url_category_urls",
    "update_zscaler_blocklist",
    "set_zscaler_url_filtering_rule_state",
    "set_zscaler_app_segment_enabled",
    "activate_zscaler_changes",
}


def test_the_provider_is_registered_with_a_shaped_dummy_and_lists_its_tools():
    assert PROVIDER_TOOLS["zscaler"] is zscaler.build_tools
    assert build_dummy_token("zscaler") == "dummy||||__dummy__||__dummy__||__dummy__"
    assert {t.name for t in build_provider_tools()["zscaler"]} == READ_TOOLS | WRITE_TOOLS


def test_reads_are_read_only_and_writes_declare_writes():
    defs = zscaler.build_tools(build_dummy_token("zscaler"), CallableToolExecutor())
    assert {d.name for d in defs} == READ_TOOLS | WRITE_TOOLS
    assert all(d.read_only and not d.writes for d in defs if d.name in READ_TOOLS)
    assert all(d.writes and not d.read_only for d in defs if d.name in WRITE_TOOLS)
    assert {d.name for d in defs if d.always_ask} == {"activate_zscaler_changes", "set_zscaler_app_segment_enabled"}
    assert all(d.source == "integration:zscaler" for d in defs)
    types = {t.name: t.tool_type for t in build_provider_tools()["zscaler"]}
    assert {types[n] for n in WRITE_TOOLS} == {"write"}
    assert {types[n] for n in READ_TOOLS} == {"read"}


def test_the_catalog_entry_asks_for_the_secret_and_the_client_fields():
    entry = PROVIDER_CATALOG["zscaler"]
    assert entry["fields"] == ["api_key"]
    assert set(entry["extra_fields"]) == {"vanity_domain", "client_id", "customer_id", "cloud"}
    assert entry["integration_types"] == ["network_security"]
    assert entry["logo"] == "/logos/zscaler.svg"


@pytest.mark.parametrize(
    ("vanity", "cloud", "token_url", "api_url"),
    [
        ("acme", "", "https://acme.zslogin.net/oauth2/v1/token", "https://api.zsapi.net"),
        (
            "https://ACME.zslogin.net/",
            "production",
            "https://acme.zslogin.net/oauth2/v1/token",
            "https://api.zsapi.net",
        ),
        ("acme.zslogin.net", "beta", "https://acme.zsloginbeta.net/oauth2/v1/token", "https://api.beta.zsapi.net"),
    ],
)
def test_the_token_and_api_urls_follow_the_vanity_domain_and_the_cloud(vanity, cloud, token_url, api_url):
    assert zscaler.zscaler_token_url(vanity, cloud) == token_url
    assert zscaler.zscaler_api_url(cloud) == api_url


def test_the_headers_carry_the_bearer_only_when_there_is_one():
    assert "Authorization" not in zscaler.build_zscaler_headers()
    assert zscaler.build_zscaler_headers("b")["Authorization"] == "Bearer b"


# --- Auth ----------------------------------------------------------------------


async def test_missing_credentials_are_refused_without_a_call(monkeypatch):
    router = _Router()
    logins: list = []
    executor = _build(monkeypatch, router, token="acme||||||client||", logins=logins)
    result = await _run(executor, "get_zscaler_activation_status")
    assert "credentials are not configured" in result.content
    assert router.calls == [] and logins == []


async def test_an_invalid_vanity_domain_is_refused_without_a_call(monkeypatch):
    router = _Router()
    # A path or a host suffix is cut off (acme/../x is acme); a name with other characters is refused.
    assert zscaler.zscaler_vanity("acme/../evil") == "acme"
    executor = _build(monkeypatch, router, token="ac me@evil||||||client||secret")
    result = await _run(executor, "get_zscaler_activation_status")
    assert "vanity domain is not valid" in result.content
    assert router.calls == []


async def test_the_bearer_is_cached_across_calls_and_sent(monkeypatch):
    router = _Router({("get", "/zia/api/v1/status"): {"status": "ACTIVE"}})
    logins: list = []
    executor = _build(monkeypatch, router, logins=logins)
    await _run(executor, "get_zscaler_activation_status")
    await _run(executor, "get_zscaler_activation_status")
    assert logins == [("acme", "", "client-recorded", "secret-recorded")]
    assert all(c["headers"]["Authorization"] == "Bearer bearer-recorded" for c in router.calls)
    assert router.calls[0]["url"] == "https://api.zsapi.net/zia/api/v1/status"


async def test_a_refused_token_answers_the_auth_error(monkeypatch):
    async def _refused(*_args):
        return None, 0, "HTTP 401: the client credentials were refused"

    router = _Router()
    monkeypatch.setattr(zscaler, "safe_request", router)
    monkeypatch.setattr(zscaler, "request_zscaler_token", _refused)
    executor = CallableToolExecutor()
    zscaler.build_tools(_TOKEN, executor)
    result = await _run(executor, "list_zscaler_url_categories")
    assert "Failed to authenticate with Zscaler" in result.content
    assert router.calls == []


async def test_the_token_request_posts_client_credentials_with_the_oneapi_audience(monkeypatch):
    seen: dict[str, Any] = {}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, url, data=None, headers=None):
            seen.update(url=url, data=data)
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})

    monkeypatch.setattr(zscaler, "egress_client", lambda **_kw: _Client())
    token, ttl, err = await zscaler.request_zscaler_token("acme", "", "cid", "sec")
    assert (token, err) == ("t", "") and ttl == 3600 - 120
    assert seen["url"] == "https://acme.zslogin.net/oauth2/v1/token"
    assert seen["data"]["grant_type"] == "client_credentials"
    assert seen["data"]["audience"] == "https://api.zscaler.com"


# --- ZIA reads -----------------------------------------------------------------


async def test_the_activation_status_says_when_changes_are_pending(monkeypatch):
    router = _Router({("get", "/zia/api/v1/status"): {"status": "PENDING"}})
    result = await _run(_build(monkeypatch, router), "get_zscaler_activation_status")
    assert "PENDING" in result.content and "activate_zscaler_changes" in result.content


async def test_list_url_categories_filters_by_name(monkeypatch):
    router = _Router(
        {
            ("get", "/zia/api/v1/urlCategories/lite"): [
                CATEGORY,
                {"id": "NEWS_AND_MEDIA", "configuredName": "News", "superCategory": "NEWS_AND_MEDIA"},
            ]
        }
    )
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_zscaler_url_categories", custom_only=True, search="ctem")
    assert "1 URL categor(ies)" in result.content
    assert "CUSTOM_01: Blocked by CTEM (custom, super category USER_DEFINED, 2 custom URL(s))" in result.content
    assert router.calls[0]["params"] == {"customOnly": "true"}


async def test_a_lite_category_without_url_list_never_claims_zero_urls(monkeypatch):
    router = _Router(
        {
            ("get", "/zia/api/v1/urlCategories/lite"): [
                {"id": "CUSTOM_02", "configuredName": "Counted", "customCategory": True, "customUrlsCount": 7},
                {"id": "CUSTOM_03", "configuredName": "Bare", "customCategory": True},
            ]
        }
    )
    result = await _run(_build(monkeypatch, router), "list_zscaler_url_categories")
    assert "CUSTOM_02: Counted (custom, super category ?, 7 custom URL(s))" in result.content
    assert "CUSTOM_03: Bare (custom, super category ?, custom URLs: get_zscaler_url_category)" in result.content
    assert "0 custom URL(s)" not in result.content


async def test_get_url_category_shows_urls_and_keywords(monkeypatch):
    router = _Router({("get", "/zia/api/v1/urlCategories/CUSTOM_01"): CATEGORY})
    result = await _run(_build(monkeypatch, router), "get_zscaler_url_category", category_id="CUSTOM_01")
    assert "urls: bad.example.com, evil.example.net" in result.content
    assert "keywords: phish" in result.content


async def test_lookup_sends_the_urls_and_names_the_security_alert(monkeypatch):
    router = _Router(
        {
            ("post", "/zia/api/v1/urlLookup"): [
                {
                    "url": "evil.example.net",
                    "urlClassifications": ["OTHER_SECURITY"],
                    "urlClassificationsWithSecurityAlert": ["PHISHING"],
                },
                {"url": "news.example.org", "urlClassifications": ["NEWS_AND_MEDIA"]},
            ]
        }
    )
    executor = _build(monkeypatch, router)
    result = await _run(executor, "lookup_zscaler_url_categories", urls="evil.example.net, news.example.org")
    assert "evil.example.net: OTHER_SECURITY | security alert: PHISHING" in result.content
    assert "news.example.org: NEWS_AND_MEDIA" in result.content
    assert router.calls[0]["json"] == ["evil.example.net", "news.example.org"]
    assert "retry_statuses" in router.calls[0]


async def test_lookup_refuses_more_than_100_urls_without_a_call(monkeypatch):
    router = _Router()
    urls = ",".join(f"u{i}.example.com" for i in range(101))
    result = await _run(_build(monkeypatch, router), "lookup_zscaler_url_categories", urls=urls)
    assert "at most 100" in result.content and router.calls == []


async def test_url_filtering_rules_are_listed_in_order(monkeypatch):
    second = {**URL_RULE, "id": 102, "order": 2, "name": "Caution on news", "action": "CAUTION"}
    router = _Router({("get", "/zia/api/v1/urlFilteringRules"): [second, URL_RULE]})
    result = await _run(_build(monkeypatch, router), "list_zscaler_url_filtering_rules")
    content = result.content
    assert content.index("Block CTEM destinations") < content.index("Caution on news")
    assert "101 #1 Block CTEM destinations: BLOCK (enabled)" in content
    assert "groups Engineering" in content


async def test_firewall_rules_show_destinations(monkeypatch):
    router = _Router(
        {
            ("get", "/zia/api/v1/firewallFilteringRules"): [
                {
                    "id": 5,
                    "order": 1,
                    "name": "Block RDP out",
                    "action": "BLOCK_DROP",
                    "state": "ENABLED",
                    "nwServices": [{"id": 1, "name": "RDP"}],
                }
            ]
        }
    )
    result = await _run(_build(monkeypatch, router), "list_zscaler_firewall_rules")
    assert "5 #1 Block RDP out: BLOCK_DROP (enabled)" in result.content and "services RDP" in result.content


async def test_url_lists_read_both_lists(monkeypatch):
    router = _Router(
        {
            ("get", "/zia/api/v1/security/advanced"): {"blacklistUrls": ["evil.example.net"]},
            ("get", "/zia/api/v1/security"): {"whitelistUrls": []},
        }
    )
    result = await _run(_build(monkeypatch, router), "get_zscaler_url_lists")
    assert "Blocklist (1): evil.example.net" in result.content and "Allowlist (0): empty" in result.content


async def test_locations_page_with_the_size(monkeypatch):
    rows = [{"id": i, "name": f"Site {i}", "country": "FRANCE", "ipAddresses": ["203.0.113.1"]} for i in range(2)]
    router = _Router({("get", "/zia/api/v1/locations"): rows})
    result = await _run(_build(monkeypatch, router), "list_zscaler_locations", count=2)
    assert "2 location(s)" in result.content and "page=2" in result.content
    assert router.calls[0]["params"] == {"page": 1, "pageSize": 2}


# --- ZPA reads -----------------------------------------------------------------


async def test_zpa_tools_need_the_customer_id(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router, token="acme||||||client||secret")
    for name in ("list_zscaler_app_segments", "list_zscaler_segment_groups", "list_zscaler_access_policy_rules"):
        result = await _run(executor, name)
        assert "ZPA customer ID is not configured" in result.content
    assert router.calls == []


async def test_app_segments_list_domains_ports_and_pages_on_total_pages(monkeypatch):
    router = _Router({("get", f"{_ZPA}/application"): {"list": [SEGMENT], "totalPages": "3", "totalCount": "60"}})
    result = await _run(_build(monkeypatch, router), "list_zscaler_app_segments", search="erp")
    assert "1 application segment(s) of 60" in result.content
    assert "Finance ERP (enabled, segment group Finance)" in result.content
    assert "domains erp.acme.internal | tcp 443-443" in result.content
    assert "page=2" in result.content
    assert router.calls[0]["params"] == {"search": "erp", "page": 1, "pagesize": 50}


async def test_get_app_segment_shows_server_groups(monkeypatch):
    router = _Router({("get", f"{_ZPA}/application/{SEGMENT['id']}"): SEGMENT})
    result = await _run(_build(monkeypatch, router), "get_zscaler_app_segment", segment_id=SEGMENT["id"])
    assert "server groups: ERP servers" in result.content


async def test_access_policy_rules_show_their_conditions(monkeypatch):
    rule = {
        "id": "9",
        "ruleOrder": "1",
        "name": "Finance users to ERP",
        "action": "ALLOW",
        "conditions": [{"operands": [{"objectType": "APP", "name": "Finance ERP"}]}],
    }
    router = _Router({("get", f"{_ZPA}/policySet/rules/policyType/ACCESS_POLICY"): {"list": [rule], "totalPages": "1"}})
    result = await _run(_build(monkeypatch, router), "list_zscaler_access_policy_rules")
    assert "9 #1 Finance users to ERP: ALLOW" in result.content and "when APP=Finance ERP" in result.content
    assert "page=2" not in result.content


async def test_app_connectors_show_state_and_version(monkeypatch):
    connector = {
        "id": "3",
        "name": "dc1-connector",
        "controlChannelStatus": "ZPN_STATUS_AUTHENTICATED",
        "currentVersion": "24.1.1",
        "appConnectorGroupName": "DC1",
        "enabled": True,
    }
    router = _Router({("get", f"{_ZPA}/connector"): {"list": [connector], "totalPages": "1"}})
    result = await _run(_build(monkeypatch, router), "list_zscaler_app_connectors")
    assert "dc1-connector (ZPN_STATUS_AUTHENTICATED, version 24.1.1, group DC1, enabled)" in result.content


async def test_a_read_error_is_answered(monkeypatch):
    router = _Router(error="Error: Zscaler list URL categories failed: HTTP 403")
    result = await _run(_build(monkeypatch, router), "list_zscaler_url_categories")
    assert "HTTP 403" in result.content


# --- Writes --------------------------------------------------------------------


async def test_add_urls_to_a_category_sends_the_list_action_and_never_retries(monkeypatch):
    router = _Router(
        {
            ("get", "/zia/api/v1/urlCategories/CUSTOM_01"): CATEGORY,
            ("put", "/zia/api/v1/urlCategories/CUSTOM_01"): CATEGORY,
        }
    )
    executor = _build(monkeypatch, router)
    result = await _run(executor, "update_zscaler_url_category_urls", category_id="CUSTOM_01", urls="new.example.com")
    put = router.calls[1]
    assert put["method"] == "put" and put["params"] == {"action": "ADD_TO_LIST"}
    assert put["json"]["urls"] == ["new.example.com"] and put["json"]["configuredName"] == "Blocked by CTEM"
    assert "retry_statuses" not in put
    assert "1 URL(s) added to Zscaler URL category Blocked by CTEM" in result.content
    assert "activate_zscaler_changes" in result.content


async def test_remove_urls_from_a_category_and_a_bad_action_is_refused(monkeypatch):
    router = _Router(
        {
            ("get", "/zia/api/v1/urlCategories/CUSTOM_01"): CATEGORY,
            ("put", "/zia/api/v1/urlCategories/CUSTOM_01"): CATEGORY,
        }
    )
    executor = _build(monkeypatch, router)
    refused = await _run(executor, "update_zscaler_url_category_urls", category_id="CUSTOM_01", urls="a", action="wipe")
    assert "action must be add or remove" in refused.content and router.calls == []
    await _run(
        executor, "update_zscaler_url_category_urls", category_id="CUSTOM_01", urls="bad.example.com", action="remove"
    )
    assert router.calls[1]["params"] == {"action": "REMOVE_FROM_LIST"}


async def test_the_blocklist_update_posts_the_urls(monkeypatch):
    router = _Router({("post", "/zia/api/v1/security/advanced/blacklistUrls"): None})
    result = await _run(_build(monkeypatch, router), "update_zscaler_blocklist", urls="evil.example.net")
    call = router.calls[0]
    assert call["params"] == {"action": "ADD_TO_LIST"} and call["json"] == {"blacklistUrls": ["evil.example.net"]}
    assert "retry_statuses" not in call
    assert "added to the Zscaler blocklist" in result.content


async def test_a_url_filtering_rule_is_written_back_whole_with_its_new_state(monkeypatch):
    router = _Router(
        {
            ("get", "/zia/api/v1/urlFilteringRules/101"): dict(URL_RULE),
            ("put", "/zia/api/v1/urlFilteringRules/101"): {},
        }
    )
    executor = _build(monkeypatch, router)
    bad = await _run(executor, "set_zscaler_url_filtering_rule_state", rule_id="101", state="off")
    assert "state must be one of" in bad.content and router.calls == []
    result = await _run(executor, "set_zscaler_url_filtering_rule_state", rule_id="101", state="disabled")
    put = router.calls[1]
    assert put["json"]["state"] == "DISABLED" and put["json"]["name"] == URL_RULE["name"]
    assert "Block CTEM destinations disabled" in result.content


async def test_an_app_segment_is_disabled_by_writing_it_back(monkeypatch):
    router = _Router(
        {
            ("get", f"{_ZPA}/application/{SEGMENT['id']}"): dict(SEGMENT),
            ("put", f"{_ZPA}/application/{SEGMENT['id']}"): None,
        }
    )
    result = await _run(
        _build(monkeypatch, router), "set_zscaler_app_segment_enabled", segment_id=SEGMENT["id"], enabled=False
    )
    assert router.calls[1]["json"]["enabled"] is False
    assert "Finance ERP disabled" in result.content


async def test_activate_posts_and_reports_the_status(monkeypatch):
    router = _Router({("post", "/zia/api/v1/status/activate"): {"status": "ACTIVE"}})
    result = await _run(_build(monkeypatch, router), "activate_zscaler_changes")
    assert router.calls[0]["json"] == {} and "retry_statuses" not in router.calls[0]
    assert "ZIA changes activated (status ACTIVE)" in result.content


async def test_a_write_on_a_missing_category_writes_nothing(monkeypatch):
    router = _Router({("get", "/zia/api/v1/urlCategories/CUSTOM_99"): {}})
    result = await _run(
        _build(monkeypatch, router), "update_zscaler_url_category_urls", category_id="CUSTOM_99", urls="a.example.com"
    )
    assert "was not found" in result.content
    assert [c["method"] for c in router.calls] == ["get"]


# --- Connection test -----------------------------------------------------------


async def test_validate_connection_reads_zia_then_zpa(monkeypatch):
    seen: list[str] = []

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def get(self, url, params=None, headers=None):
            seen.append(url)
            return httpx.Response(200, json={"status": "ACTIVE"} if "zia" in url else {"list": []})

    async def _login(*_args):
        return "b", 3000, ""

    monkeypatch.setattr(zscaler, "request_zscaler_token", _login)
    monkeypatch.setattr(zscaler, "egress_client", lambda **_kw: _Client())
    ok, message = await zscaler.validate_connection("acme", "", "72058304855015424", "cid", "sec")
    assert ok and message == "Zscaler is connected (ZIA and ZPA)."
    assert seen == [
        "https://api.zsapi.net/zia/api/v1/status",
        f"https://api.zsapi.net{_ZPA}/segmentGroup",
    ]


async def test_validate_connection_refuses_missing_fields_without_a_call():
    ok, message = await zscaler.validate_connection("", "", "", "cid", "sec")
    assert not ok and "credentials are not configured" in message
