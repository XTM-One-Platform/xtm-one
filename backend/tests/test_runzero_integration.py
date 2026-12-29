"""runZero integration (#3929, slice 5): asset discovery read and write tools on recorded fixtures.

Every runZero call goes through ``safe_request`` (monkeypatched with a router
answering recorded payloads, shapes from the runZero API v1.0 reference), so no
network is touched and no tenant is needed.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG, build_dummy_token, build_provider_tools
from app.integrations.providers import runzero
from app.integrations.providers.runzero import client
from app.services.integration_tools import PROVIDER_TOOLS
from app.tools.base import CallableToolExecutor, ToolCall

_TOKEN = "||OT-recorded-token"
ASSET_ID = "7c2b7d0e-1a2b-4c3d-9e8f-0a1b2c3d4e5f"
SITE_ID = "3f1e2d4c-5b6a-4978-8f9e-0d1c2b3a4f5e"
TASK_ID = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"

ASSET = {
    "id": ASSET_ID,
    "names": ["web-01", "web-01.acme.local"],
    "addresses": ["10.0.4.21"],
    "type": "Server",
    "os_vendor": "Microsoft",
    "os": "Windows Server",
    "os_version": "2019",
    "alive": True,
    "site_name": "HQ",
    "service_count": 3,
    "first_seen": 1764892800,
    "last_seen": 1764979200,
    "tags": {"owner": "netops"},
    "hw_vendor": "Dell",
    "hw": "PowerEdge R640",
    "macs": ["00:11:22:33:44:55"],
    "owners": [{"name": "netops@acme.example"}],
    "services": [
        {
            "service_address": "10.0.4.21",
            "service_port": "443",
            "service_transport": "tcp",
            "service_summary": "IIS 10.0 TLS",
        }
    ],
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
        path = url.split("/api/v1.0", 1)[1]
        return _Resp(self.routes.get((method, path))), None


def _build(monkeypatch, router: _Router, token: str = _TOKEN) -> CallableToolExecutor:
    monkeypatch.setattr(client, "safe_request", router)
    executor = CallableToolExecutor()
    runzero.build_tools(token, executor)
    return executor


async def _run(executor: CallableToolExecutor, name: str, **arguments: Any):
    return await executor.execute_tool(ToolCall(id="c", name=name, arguments=arguments))


READ_TOOLS = {
    "list_runzero_assets",
    "get_runzero_asset",
    "list_runzero_services",
    "list_runzero_vulnerabilities",
    "list_runzero_software",
    "list_runzero_sites",
    "list_runzero_explorers",
    "list_runzero_tasks",
    "get_runzero_task",
    "get_runzero_organization",
}
WRITE_TOOLS = {
    "update_runzero_asset_tags",
    "set_runzero_asset_comments",
    "start_runzero_scan",
    "stop_runzero_task",
    "delete_runzero_assets",
}


# --- Registration and catalog -------------------------------------------------


def test_the_provider_is_registered_with_a_url_dummy_and_lists_its_tools():
    assert PROVIDER_TOOLS["runzero"] is runzero.build_tools
    assert "||" in build_dummy_token("runzero")
    assert {t.name for t in build_provider_tools()["runzero"]} == READ_TOOLS | WRITE_TOOLS


def test_reads_are_read_only_and_writes_declare_writes():
    defs = runzero.build_tools(build_dummy_token("runzero"), CallableToolExecutor())
    assert {d.name for d in defs} == READ_TOOLS | WRITE_TOOLS
    assert all(d.read_only and not d.writes for d in defs if d.name in READ_TOOLS)
    assert all(d.writes and not d.read_only for d in defs if d.name in WRITE_TOOLS)
    assert {d.name for d in defs if d.always_ask} == {"start_runzero_scan", "delete_runzero_assets"}
    assert all(d.source == "integration:runzero" for d in defs)


def test_the_catalog_entry_asks_for_the_token_and_an_optional_console_url():
    entry = PROVIDER_CATALOG["runzero"]
    assert entry["fields"] == ["api_key"]
    assert set(entry["extra_fields"]) == {"base_url"}
    assert "cmdb" in entry["integration_types"]
    assert entry["logo"] == "/logos/runzero.svg"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", "https://console.runzero.com"),
        ("runzero.acme.local", "https://runzero.acme.local"),
        ("  https://runzero.acme.local/api/v1.0/  ", "https://runzero.acme.local"),
        ("http://10.0.0.5:8443", "http://10.0.0.5:8443"),
    ],
)
def test_the_console_url_defaults_and_drops_any_path(raw, expected):
    assert client.runzero_base_url(raw) == expected


def test_the_headers_carry_the_bearer():
    assert client.build_runzero_headers("t")["Authorization"] == "Bearer t"


async def test_a_call_retries_and_answers_a_refusal_only_when_its_caller_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    router = _Router()
    monkeypatch.setattr(client, "safe_request", router)
    api = client.api_root("")
    async with httpx.AsyncClient() as http:
        await client.call(http, api, "t", "get", client.ASSETS_EXPORT, "read", params={"fields": "id"}, refusals=True)
        await client.call(http, api, "t", "get", client.SOFTWARE_EXPORT, "read", retry=True)
    inventory, tool = router.calls
    assert inventory["url"] == "https://console.runzero.com/api/v1.0/export/org/assets.json"
    assert inventory["expected_statuses"] == {401, 403} and "retry_statuses" not in inventory
    assert tool["retry_statuses"] == {502, 503, 504} and "expected_statuses" not in tool


# --- Auth ----------------------------------------------------------------------


async def test_a_missing_token_is_refused_without_a_call(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router, token="https://runzero.acme.local||")
    result = await _run(executor, "list_runzero_assets")
    assert "API token is not configured" in result.content
    assert router.calls == []


async def test_a_self_hosted_console_is_called_with_the_bearer(monkeypatch):
    router = _Router({("get", "/org"): {"id": "org-1", "name": "Acme", "asset_count": 812}})
    executor = _build(monkeypatch, router, token="https://runzero.acme.local||OT-x")
    result = await _run(executor, "get_runzero_organization")
    assert "runZero organization Acme (org-1)" in result.content and "assets: 812" in result.content
    call = router.calls[0]
    assert call["url"] == "https://runzero.acme.local/api/v1.0/org"
    assert call["headers"]["Authorization"] == "Bearer OT-x"


# --- Reads ---------------------------------------------------------------------


async def test_list_assets_sends_the_search_and_caps_the_rows(monkeypatch):
    router = _Router({("get", "/org/assets"): [ASSET, {**ASSET, "id": "b", "alive": False}]})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_runzero_assets", search="os:windows", count=1)
    assert "web-01, web-01.acme.local" in result.content
    assert "Server, Microsoft Windows Server 2019" in result.content
    assert "10.0.4.21 | site HQ | 3 service(s)" in result.content
    assert "tags: owner=netops" in result.content
    assert "2 asset(s) (first 1 of 2" in result.content
    assert router.calls[0]["params"] == {"search": "os:windows"}
    assert router.calls[0]["retry_statuses"]


async def test_get_asset_reads_hardware_owners_and_services(monkeypatch):
    router = _Router({("get", f"/org/assets/{ASSET_ID}"): ASSET})
    executor = _build(monkeypatch, router)
    result = await _run(executor, "get_runzero_asset", asset_id=ASSET_ID)
    assert "hardware: Dell PowerEdge R640" in result.content
    assert "owners: netops@acme.example" in result.content
    assert "service: 10.0.4.21:443/tcp IIS 10.0 TLS" in result.content
    missing = await _run(executor, "get_runzero_asset", asset_id="nope")
    assert "was not found" in missing.content


async def test_services_and_software(monkeypatch):
    router = _Router(
        {
            ("get", "/org/services"): [
                {
                    "service_address": "10.0.4.21",
                    "service_port": "22",
                    "service_transport": "tcp",
                    "service_protocol": "ssh",
                    "service_asset_id": ASSET_ID,
                }
            ],
            ("get", "/export/org/software.json"): [
                {
                    "software_vendor": "OpenSSL",
                    "software_product": "OpenSSL",
                    "software_version": "1.1.1k",
                    "software_asset_id": ASSET_ID,
                    "software_cpe23": "cpe:2.3:a:openssl:openssl:1.1.1k",
                }
            ],
        }
    )
    executor = _build(monkeypatch, router)
    services = await _run(executor, "list_runzero_services", search="port:22")
    assert f"10.0.4.21:22/tcp ssh (asset {ASSET_ID})" in services.content
    software = await _run(executor, "list_runzero_software")
    assert "OpenSSL OpenSSL 1.1.1k on" in software.content and "cpe:2.3:a:openssl" in software.content


async def test_vulnerabilities_come_riskiest_first(monkeypatch):
    router = _Router(
        {
            ("get", "/export/org/vulnerabilities.json"): [
                {
                    "vulnerability_cve": "CVE-2023-1111",
                    "vulnerability_severity": "medium",
                    "vulnerability_name": "Low one",
                    "vulnerability_risk_score": 4.1,
                    "vulnerability_asset_id": "a",
                },
                {
                    "vulnerability_cve": "CVE-2024-3400",
                    "vulnerability_severity": "critical",
                    "vulnerability_name": "PAN-OS command injection",
                    "vulnerability_risk_score": 10,
                    "vulnerability_asset_id": ASSET_ID,
                    "vulnerability_service_address": "10.0.4.1",
                    "vulnerability_service_port": "443",
                },
            ]
        }
    )
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_runzero_vulnerabilities", search="severity:critical")
    lines = result.content.splitlines()
    assert lines[1].startswith("- CVE-2024-3400 [CRITICAL] PAN-OS command injection")
    assert "(10.0.4.1:443)" in lines[1]
    assert "CVE-2023-1111" in lines[2]


async def test_sites_explorers_and_tasks(monkeypatch):
    router = _Router(
        {
            ("get", "/org/sites"): [{"id": SITE_ID, "name": "HQ", "scope": "10.0.0.0/16"}],
            ("get", "/org/explorers"): [
                {
                    "id": "e1",
                    "name": "hq-explorer",
                    "connected": True,
                    "os": "Linux",
                    "version": "4.0",
                    "site_name": "HQ",
                }
            ],
            ("get", "/org/tasks"): [
                {
                    "id": TASK_ID,
                    "name": "Weekly",
                    "status": "processed",
                    "type": "scan",
                    "site_name": "HQ",
                    "created_at": 1764892800,
                }
            ],
            ("get", f"/org/tasks/{TASK_ID}"): {
                "id": TASK_ID,
                "name": "Weekly",
                "status": "active",
                "params": {"targets": "10.0.0.0/16"},
                "stats": {"assets": 40},
            },
        }
    )
    executor = _build(monkeypatch, router)
    assert "HQ (" in (await _run(executor, "list_runzero_sites")).content
    assert "hq-explorer (e1): connected" in (await _run(executor, "list_runzero_explorers")).content
    assert "Weekly [processed]" in (await _run(executor, "list_runzero_tasks", status="processed")).content
    task = await _run(executor, "get_runzero_task", task_id=TASK_ID)
    assert "targets: 10.0.0.0/16" in task.content and "assets=40" in task.content
    bad = await _run(executor, "list_runzero_tasks", status="running")
    assert "status must be one of" in bad.content


# --- Writes --------------------------------------------------------------------


async def test_tags_are_patched_per_asset_and_never_retried(monkeypatch):
    router = _Router()
    executor = _build(monkeypatch, router)
    result = await _run(
        executor, "update_runzero_asset_tags", asset_ids=f"{ASSET_ID}, b", add="owner=secops", remove="stale"
    )
    assert "Tags updated on 2 runZero asset(s) (owner=secops -stale)" in result.content
    assert [c["url"].split("/api/v1.0", 1)[1] for c in router.calls] == [
        f"/org/assets/{ASSET_ID}/tags",
        "/org/assets/b/tags",
    ]
    assert all(c["json"] == {"tags": "owner=secops -stale"} and "retry_statuses" not in c for c in router.calls)
    refused = await _run(executor, "update_runzero_asset_tags", asset_ids=ASSET_ID)
    assert "give tags to add or remove" in refused.content


async def test_comments_scan_stop_and_delete(monkeypatch):
    router = _Router({("put", f"/org/sites/{SITE_ID}/scan"): {"id": TASK_ID}})
    executor = _build(monkeypatch, router)
    assert (
        "Comments set"
        in (await _run(executor, "set_runzero_asset_comments", asset_id=ASSET_ID, comments="EOL host")).content
    )
    scan = await _run(executor, "start_runzero_scan", site_id=SITE_ID, targets="10.0.4.0/24, 10.0.5.10", rate=500)
    assert f"task {TASK_ID}" in scan.content and "2 target(s)" in scan.content
    assert "stopped" in (await _run(executor, "stop_runzero_task", task_id=TASK_ID)).content
    assert "2 runZero asset(s) deleted" in (await _run(executor, "delete_runzero_assets", asset_ids="a,b")).content
    calls = [(c["method"], c["url"].split("/api/v1.0", 1)[1]) for c in router.calls]
    assert calls == [
        ("patch", f"/org/assets/{ASSET_ID}/comments"),
        ("put", f"/org/sites/{SITE_ID}/scan"),
        ("post", f"/org/tasks/{TASK_ID}/stop"),
        ("post", "/org/assets/bulk/delete"),
    ]
    assert router.calls[1]["json"] == {
        "targets": "10.0.4.0/24\n10.0.5.10",
        "scan-name": "Scan started by XTM One",
        "rate": "500",
    }
    assert router.calls[3]["json"] == {"asset_ids": ["a", "b"]}
    assert all("retry_statuses" not in c for c in router.calls)


async def test_an_http_error_is_passed_through(monkeypatch):
    router = _Router(error="Error: runZero list assets failed (HTTP 403).")
    executor = _build(monkeypatch, router)
    result = await _run(executor, "list_runzero_assets")
    assert "HTTP 403" in result.content
