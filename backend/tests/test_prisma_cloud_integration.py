"""Prisma Cloud integration (#3929): cloud security posture read and write tools on recorded fixtures.

Every Prisma Cloud call goes through ``safe_request`` (monkeypatched with a
router answering recorded payloads, shapes from the Prisma Cloud CSPM API
reference) and the login through ``request_prisma_token`` (monkeypatched), so
no network is touched and no tenant is needed.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.api.v1.integration_catalog import (PROVIDER_CATALOG,
                                            build_dummy_token,
                                            build_provider_tools)
from app.integrations import http as integration_http
from app.integrations.providers import prisma_cloud
from app.services.integration_tools import PROVIDER_TOOLS
from app.tools.base import CallableToolExecutor, ToolCall

_TOKEN = "https://api2.eu.prismacloud.io||ak-recorded||sk-recorded"
POLICY = "8a6f6b4f-6f3b-4a8a-9a54-8e2a1d1d0b61"

ALERT = {
    "id": "P-1042",
    "status": "open",
    "firstSeen": 1764892800000,
    "lastSeen": 1764979200000,
    "policyId": POLICY,
    "policy": {
        "policyId": POLICY,
        "name": "AWS S3 bucket publicly readable",
        "severity": "high",
        "policyType": "config",
        "description": "The bucket ACL grants read to everyone.",
        "recommendation": "Remove the AllUsers grant.",
    },
    "resource": {
        "id": "arn:aws:s3:::acme-logs",
        "name": "acme-logs",
        "cloudType": "aws",
        "account": "acme-prod",
        "region": "eu-west-1",
        "resourceType": "S3 Bucket",
    },
    "history": [{"modifiedOn": 1764892800000, "status": "open", "modifiedBy": "System", "reason": "NEW_ALERT"}],
}
POLICY_ROW = {
    "policyId": POLICY,
    "name": "AWS S3 bucket publicly readable",
    "severity": "high",
    "policyType": "config",
    "cloudType": "aws",
    "enabled": True,
    "remediable": True,
    "systemDefault": True,
    "recommendation": "Remove the AllUsers grant.",
    "rule": {"criteria": "config from cloud.resource where api.name = 'aws-s3api-get-bucket-acl'"},
    "remediation": {"cliScriptTemplate": "aws s3api put-bucket-acl --bucket ${resourceName} --acl private"},
    "complianceMetadata": [{"standardName": "CIS v1.4.0 (AWS)"}, {"standardName": "PCI DSS v4.0"}],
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
        path = url.split("prismacloud.io", 1)[1]
        return _Resp(self.routes.get((method, path))), None


@pytest.fixture(autouse=True)
def _fresh_token_cache():
    integration_http._APP_TOKEN_CACHE.clear()
    yield
    integration_http._APP_TOKEN_CACHE.clear()


def _build(monkeypatch, router: _Router, token: str = _TOKEN, logins: list | None = None) -> CallableToolExecutor:
    async def _login(api_url, access_key_id, secret_key):
        if logins is not None:
            logins.append((api_url, access_key_id, secret_key))
        return "jwt-recorded", ""

    monkeypatch.setattr(prisma_cloud, "safe_request", router)
    monkeypatch.setattr(prisma_cloud, "request_prisma_token", _login)
    executor = CallableToolExecutor()
    prisma_cloud.build_tools(token, executor)
    return executor


async def _run(executor: CallableToolExecutor, name: str, **arguments: Any):
    return await executor.execute_tool(ToolCall(id="c", name=name, arguments=arguments))


# --- Registration and catalog -------------------------------------------------

READ_TOOLS = {
    "list_prisma_cloud_alerts",
    "get_prisma_cloud_alert",
    "list_prisma_cloud_policies",
    "get_prisma_cloud_policy",
    "list_prisma_cloud_accounts",
    "get_prisma_cloud_compliance_posture",
    "get_prisma_cloud_inventory",
    "search_prisma_cloud_resources",
    "search_prisma_cloud_vulnerabilities",
    "get_prisma_cloud_remediation_commands",
}
WRITE_TOOLS = {
    "dismiss_prisma_cloud_alerts",
    "reopen_prisma_cloud_alerts",
    "remediate_prisma_cloud_alert",
    "set_prisma_cloud_policy_enabled",
}


def test_the_provider_is_registered_with_a_shaped_dummy_and_lists_its_tools():
    assert PROVIDER_TOOLS["prisma_cloud"] is prisma_cloud.build_tools
    assert build_dummy_token("prisma_cloud") == "https://dummy.example.com||__dummy__||__dummy__"
    assert {t.name for t in build_provider_tools()["prisma_cloud"]} == READ_TOOLS | WRITE_TOOLS


def test_reads_are_read_only_and_writes_declare_writes():
    defs = prisma_cloud.build_tools(build_dummy_token("prisma_cloud"), CallableToolExecutor())
    assert {d.name for d in defs} == READ_TOOLS | WRITE_TOOLS
    assert all(d.read_only and not d.writes for d in defs if d.name in READ_TOOLS)
    assert all(d.writes and not d.read_only for d in defs if d.name in WRITE_TOOLS)
    assert {d.name for d in defs if d.always_ask} == {"remediate_prisma_cloud_alert"}
    assert all(d.source == "integration:prisma_cloud" for d in defs)
    types = {t.name: t.tool_type for t in build_provider_tools()["prisma_cloud"]}
    assert {types[n] for n in WRITE_TOOLS} == {"write"}
    assert {types[n] for n in READ_TOOLS} == {"read"}


def test_the_catalog_entry_asks_for_the_secret_the_key_id_and_an_optional_stack_url():
    entry = PROVIDER_CATALOG["prisma_cloud"]
    assert entry["fields"] == ["api_key"]
    assert set(entry["extra_fields"]) == {"access_key_id", "api_url"}
    assert "cloud_security" in entry["integration_types"]
    assert entry["logo"] == "/logos/prisma-cloud.svg"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", "https://api.prismacloud.io"),
        ("api2.eu.prismacloud.io", "https://api2.eu.prismacloud.io"),
        ("https://app2.eu.prismacloud.io/home", "https://api2.eu.prismacloud.io"),
        ("https://app.prismacloud.io", "https://api.prismacloud.io"),
        ("  https://api.anz.prismacloud.io/  ", "https://api.anz.prismacloud.io"),
    ],
)
def test_the_api_url_defaults_maps_the_console_host_and_drops_any_path(raw, expected):
    assert prisma_cloud.prisma_api_url(raw) == expected


def test_the_headers_carry_the_jwt_only_when_there_is_one():
    assert "x-redlock-auth" not in prisma_cloud.build_prisma_headers()
    assert prisma_cloud.build_prisma_headers("j")["x-redlock-auth"] == "j"


# --- Auth ----------------------------------------------------------------------


async def test_missing_credentials_are_refused_without_a_call(monkeypatch):
    router = _Router()
    logins: list = []
    executor = _build(monkeypatch, router, token="||ak||", logins=logins)
    result = await _run(executor, "list_prisma_cloud_accounts")
    assert "credentials are not configured" in result.content
    assert router.calls == [] and logins == []


async def test_the_login_jwt_is_cached_across_calls(monkeypatch):
    router = _Router({("get", "/cloud/name"): [{"id": "111122223333", "name": "acme-prod", "cloudType": "aws"}]})
    logins: list = []
    executor = _build(monkeypatch, router, logins=logins)
    await _run(executor, "list_prisma_cloud_accounts")
    await _run(executor, "list_prisma_cloud_accounts")
    assert logins == [("https://api2.eu.prismacloud.io", "ak-recorded", "sk-recorded")]
    assert all(c["headers"]["x-redlock-auth"] == "jwt-recorded" for c in router.calls)


async def test_a_refused_login_answers_the_auth_error(monkeypatch):
    async def _refused(*_args):
        return None, "HTTP 401: the access key was refused"

    router = _Router()
    monkeypatch.setattr(prisma_cloud, "safe_request", router)
    monkeypatch.setattr(prisma_cloud, "request_prisma_token", _refused)
    executor = CallableToolExecutor()
    prisma_cloud.build_tools(_TOKEN, executor)
    result = await _run(executor, "list_prisma_cloud_alerts")
    assert "Failed to authenticate with Prisma Cloud" in result.content
    assert router.calls == []


# --- Reads ---------------------------------------------------------------------


async def test_list_alerts_sends_the_filters_and_the_window_and_pages(monkeypatch):
    router = _Router({("get", "/v2/alert"): {"items": [ALERT], "totalRows": 3, "nextPageToken": "tok2"}})
    executor = _build(monkeypatch, router)
    result = await _run(
        executor, "list_prisma_cloud_alerts", severity="HIGH", cloud_type="aws", time_amount=7, time_unit="day"
    )
    assert "P-1042 [HIGH] open: AWS S3 bucket publicly readable" in result.content
    assert "acme-logs (arn:aws:s3:::acme-logs)" in result.content
    assert "1 alert(s) of 3" in result.content and "page_token=tok2" in result.content
    params = router.calls[0]["params"]
    assert params["alert.status"] == "open" and params["policy.severity"] == "high"
    assert params["cloud.type"] == "aws"
    assert (params["timeType"], params["timeAmount"], params["timeUnit"]) == ("relative", "7", "day")
    assert "policy.id" not in params
    assert router.calls[0]["retry_statuses"]


async def test_list_alerts_refuses_an_unknown_enum_without_a_call(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_prisma_cloud_alerts", severity="urgent")
    assert "severity must be one of" in result.content
    assert router.calls == []


async def test_get_alert_shows_the_policy_and_the_history(monkeypatch):
    router = _Router({("get", "/alert/P-1042"): ALERT})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_prisma_cloud_alert", alert_id="P-1042")
    assert "recommendation: Remove the AllUsers grant." in result.content
    assert "history: 2025-12-05 00:00 open by System NEW_ALERT" in result.content


async def test_policies_list_and_detail(monkeypatch):
    router = _Router({("get", "/v2/policy"): [POLICY_ROW], ("get", f"/policy/{POLICY}"): POLICY_ROW})
    executor = _build(monkeypatch, router)
    listing = await _run(executor, "list_prisma_cloud_policies", severity="high", enabled="true")
    assert (
        f"{POLICY} [HIGH] AWS S3 bucket publicly readable (config, aws; enabled, remediable, default)"
        in listing.content
    )
    assert router.calls[0]["params"]["policy.enabled"] == "true"
    detail = await _run(executor, "get_prisma_cloud_policy", policy_id=POLICY)
    assert "remediation CLI: aws s3api put-bucket-acl" in detail.content
    assert "compliance: CIS v1.4.0 (AWS), PCI DSS v4.0" in detail.content


async def test_compliance_posture_sorts_standards_by_failed_resources(monkeypatch):
    posture = {
        "summary": {
            "failedResources": 12,
            "passedResources": 88,
            "totalResources": 100,
            "highSeverityFailedResources": 5,
        },
        "complianceDetails": [
            {"id": "a", "name": "PCI DSS v4.0", "failedResources": 2, "passedResources": 40, "assignedPolicies": 30},
            {
                "id": "b",
                "name": "CIS v1.4.0 (AWS)",
                "failedResources": 9,
                "passedResources": 60,
                "assignedPolicies": 50,
            },
        ],
    }
    router = _Router({("get", "/v2/compliance/posture"): posture})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_prisma_cloud_compliance_posture")
    assert "Overall: 12 failed, 88 passed of 100 resources" in result.content
    assert result.content.index("CIS v1.4.0") < result.content.index("PCI DSS")


async def test_inventory_groups_by_the_requested_dimension(monkeypatch):
    inventory = {
        "summary": {"totalResources": 40, "failedResources": 6, "passedResources": 30, "unscannedResources": 4},
        "groupedAggregates": [
            {"cloudTypeName": "aws", "accountName": "acme-prod", "totalResources": 40, "failedResources": 6}
        ],
    }
    router = _Router({("get", "/v2/inventory"): inventory})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_prisma_cloud_inventory", group_by="cloud.region")
    assert "Total: 40 resources, 6 failed, 30 passed, 4 unscanned" in result.content
    assert "aws | acme-prod: 40 resources, 6 failed" in result.content
    assert router.calls[0]["params"]["groupBy"] == "cloud.region"


async def test_config_search_takes_config_rql_only(monkeypatch):
    found = {
        "items": [
            {
                "id": "i-0abc",
                "name": "web-1",
                "cloudType": "aws",
                "accountName": "acme-prod",
                "regionName": "AWS Ireland",
                "resourceType": "EC2 Instance",
            }
        ],
        "totalRows": 1,
    }
    router = _Router({("post", "/search/api/v2/config"): found})
    executor = _build(monkeypatch, router)
    refused = await _run(executor, "search_prisma_cloud_resources", query="event from cloud.audit_logs")
    assert "must be a config RQL query" in refused.content and router.calls == []
    query = "config from cloud.resource where api.name = 'aws-ec2-describe-instances'"
    result = await _run(executor, "search_prisma_cloud_resources", query=query)
    assert "web-1 (i-0abc)" in result.content
    assert router.calls[0]["json"]["query"] == query and router.calls[0]["retry_statuses"]


async def test_vulnerability_search_by_cve_and_by_asset(monkeypatch):
    by_cve = {
        "data": {
            "items": [
                {
                    "cveId": "CVE-2024-3094",
                    "severity": "critical",
                    "cvssScore": 10,
                    "totalImpactedAssets": 3,
                    "exploitable": True,
                }
            ],
            "totalVulnerabilities": 1,
        }
    }
    router = _Router({("post", "/uve/api/v1/vulnerabilities/search"): by_cve})
    executor = _build(monkeypatch, router)
    result = await _run(
        executor, "search_prisma_cloud_vulnerabilities", query="vulnerability where severity IN ('critical')"
    )
    assert "CVE-2024-3094 [CRITICAL] CVSS 10, 3 asset(s), exploitable" in result.content
    assert router.calls[0]["params"]["view"] == "cve"
    router.routes[("post", "/uve/api/v1/vulnerabilities/search")] = {
        "assetSearchResultData": {
            "items": [{"assetName": "web-1", "unifiedAssetId": "u1", "assetType": "host", "internetExposed": True}],
            "totalAssets": 1,
        }
    }
    assets = await _run(executor, "search_prisma_cloud_vulnerabilities", query="vulnerability where x", view="asset")
    assert "web-1 (u1, host) internet-exposed" in assets.content


async def test_remediation_commands_are_read_and_run_nothing(monkeypatch):
    proposal = {
        "cliDescription": "Makes the bucket private.",
        "alertIdVsCliScript": {"P-1042": "aws s3api put-bucket-acl --bucket acme-logs --acl private"},
    }
    router = _Router({("post", "/alert/remediation"): proposal})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_prisma_cloud_remediation_commands", alert_ids="P-1042")
    assert "P-1042: aws s3api put-bucket-acl" in result.content
    assert router.calls[0]["json"]["alerts"] == ["P-1042"]


# --- Writes --------------------------------------------------------------------


async def test_dismiss_requires_a_note_and_is_never_retried(monkeypatch):
    router = _Router({("post", "/alert/dismiss"): None})
    executor = _build(monkeypatch, router)
    refused = await _run(executor, "dismiss_prisma_cloud_alerts", alert_ids="P-1042", note=" ")
    assert "note is required" in refused.content and router.calls == []
    result = await _run(executor, "dismiss_prisma_cloud_alerts", alert_ids="P-1042, P-1043", note="accepted risk")
    assert "2 Prisma Cloud alert(s) dismissed" in result.content
    call = router.calls[0]
    assert call["json"]["alerts"] == ["P-1042", "P-1043"] and call["json"]["dismissalNote"] == "accepted risk"
    assert "dismissalTimeRange" not in call["json"]
    assert "retry_statuses" not in call


async def test_snooze_sends_a_forward_relative_range(monkeypatch):
    router = _Router({("post", "/alert/dismiss"): None})
    executor = _build(monkeypatch, router)
    result = await _run(
        executor,
        "dismiss_prisma_cloud_alerts",
        alert_ids="P-1042",
        note="fix planned",
        snooze_amount=7,
        snooze_unit="day",
    )
    assert "snoozed for 7 day(s)" in result.content
    assert router.calls[0]["json"]["dismissalTimeRange"] == {
        "type": "relative",
        "value": {"amount": 7, "unit": "day"},
        "relativeTimeType": "FORWARD",
    }


async def test_reopen_remediate_and_policy_status(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    assert (
        "1 Prisma Cloud alert(s) reopened"
        in (await _run(executor, "reopen_prisma_cloud_alerts", alert_ids="P-1042")).content
    )
    assert "remediation started" in (await _run(executor, "remediate_prisma_cloud_alert", alert_id="P-1042")).content
    assert (
        "disabled" in (await _run(executor, "set_prisma_cloud_policy_enabled", policy_id=POLICY, enabled=False)).content
    )
    assert [(c["method"], c["url"].split("prismacloud.io", 1)[1]) for c in router.calls] == [
        ("post", "/alert/reopen"),
        ("patch", "/alert/remediation/P-1042"),
        ("patch", f"/policy/{POLICY}/status/false"),
    ]
    assert all("retry_statuses" not in c for c in router.calls)


async def test_an_http_error_is_passed_through(monkeypatch):
    router = _Router(error="Error: Prisma Cloud list alerts failed (HTTP 403).")
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_prisma_cloud_alerts")
    assert "HTTP 403" in result.content
