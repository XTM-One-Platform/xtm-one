"""Microsoft Azure integration (#3928): read and write tools on recorded fixtures.

The ARM token mint and every Azure Resource Manager call are monkeypatched with a router
answering recorded payloads (shapes from the Azure REST reference), so no network is
touched and no tenant is needed.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.api.v1.integration_catalog import (PROVIDER_CATALOG,
                                            build_tools_for_provider)
from app.integrations.providers import azure_cloud as azure
from app.services.integration_tools import PROVIDER_TOOLS
from app.tools.base import CallableToolExecutor, ToolCall

_TOKEN = "tenant-1||client-1||secret-1"
SUB = "00000000-0000-0000-0000-000000000001"
VM = f"/subscriptions/{SUB}/resourceGroups/rg-web/providers/Microsoft.Compute/virtualMachines/web-01"
DISK = f"/subscriptions/{SUB}/resourceGroups/rg-web/providers/Microsoft.Compute/disks/web-01-os"
NSG = f"/subscriptions/{SUB}/resourceGroups/rg-web/providers/Microsoft.Network/networkSecurityGroups/web-nsg"
VM_ROW = {
    "id": VM,
    "name": "web-01",
    "type": "microsoft.compute/virtualmachines",
    "location": "westeurope",
    "resourceGroup": "rg-web",
    "subscriptionId": SUB,
    "tags": {"env": "prod"},
}


class Router:
    def __init__(self, answers: dict[tuple[str, str], Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def __call__(
        self, _client: Any, method: str, url: str, _provider: str, _action: str, **kwargs: Any
    ) -> tuple[httpx.Response | None, str | None]:
        path = url.removeprefix(azure.ARM)
        self.calls.append((method, path, kwargs))
        answer = self.answers.get((method, path))
        if answer is None:
            return None, f"Error: unexpected {method} {path}"
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        return httpx.Response(status, json=body, request=httpx.Request(method.upper(), url)), None


@pytest.fixture
def router(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(answers: dict[tuple[str, str], Any]) -> Router:
        r = Router(answers)
        monkeypatch.setattr(azure, "safe_request", r)

        async def token(*_a: Any) -> tuple[str, str]:
            return "arm-token", ""

        monkeypatch.setattr(azure, "arm_token", token)
        return r

    return install


def _tools() -> CallableToolExecutor:
    executor = CallableToolExecutor()
    azure.build_tools(_TOKEN, executor)
    return executor


async def _run(executor: CallableToolExecutor, name: str, **args: Any) -> str:
    result = await executor.execute_tool(ToolCall(id="c", name=name, arguments=args))
    return str(getattr(result, "content", result))


def test_registered_in_catalog_and_registry() -> None:
    assert PROVIDER_TOOLS["azure_cloud"] is azure.build_tools
    entry = PROVIDER_CATALOG["azure_cloud"]
    assert isinstance(entry, dict)
    assert entry["fields"] == ["client_id", "client_secret"]
    assert "tenant_id" in entry["extra_fields"]
    names = {t.name for t in build_tools_for_provider("azure_cloud") or []}
    assert {"query_azure_resource_graph", "isolate_azure_nsg"} <= names


def test_reads_are_read_only_and_writes_declared() -> None:
    defs = {t.name: t for t in azure.build_tools(_TOKEN, CallableToolExecutor())}
    for name in (
        "list_azure_subscriptions",
        "query_azure_resource_graph",
        "list_azure_resources",
        "get_azure_resource",
    ):
        assert defs[name].read_only and not defs[name].writes
    for name in ("set_azure_resource_tags", "start_azure_vm", "stop_azure_vm", "create_azure_disk_snapshot"):
        assert defs[name].writes and not defs[name].read_only
    assert defs["isolate_azure_nsg"].always_ask


def test_split_token_and_resource_id_guard() -> None:
    assert azure.split_token("t||c||s||x") == ("t", "c", "s||x")
    assert azure.resource_id_ok(VM)
    assert not azure.resource_id_ok("/subscriptions/x/../../tenants")
    assert not azure.resource_id_ok("https://evil.example/x")


@pytest.mark.asyncio
async def test_missing_credentials_named() -> None:
    executor = CallableToolExecutor()
    azure.build_tools("||client-1||", executor)
    assert "tenant ID, client ID and client secret" in await _run(executor, "list_azure_subscriptions")


class _TokenClient:
    """An egress client whose token POST answers ``status`` or raises ``error``."""

    def __init__(self, status: int = 200, body: Any = None, error: Exception | None = None) -> None:
        self.status, self.body, self.error = status, body, error

    async def __aenter__(self) -> _TokenClient:
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None

    async def post(self, url: str, **_kwargs: Any) -> httpx.Response:
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status, json=self.body or {}, request=httpx.Request("POST", url))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client", "expected"),
    [
        (_TokenClient(401, {"error": "invalid_client"}), azure.MINT_REFUSED),
        (_TokenClient(400, {"error": "unauthorized_client"}), azure.MINT_REFUSED),
        (_TokenClient(error=httpx.ConnectError("no route to host")), azure.MINT_UNREACHABLE),
        (_TokenClient(503, {}), azure.MINT_UNREACHABLE),
    ],
)
async def test_token_failure_names_its_cause(
    monkeypatch: pytest.MonkeyPatch, client: _TokenClient, expected: str
) -> None:
    monkeypatch.setattr(azure, "egress_client", lambda **_kw: client)
    tenant = f"tenant-{expected}-{client.status}-{id(client)}"
    access, failure = await azure.arm_token(tenant, "client-1", "secret-1")
    assert access is None and failure == expected
    ok, message = await azure.validate_connection(tenant, "client-1", "secret-1")
    assert not ok
    if expected == azure.MINT_UNREACHABLE:
        assert message.startswith("Could not reach Microsoft Entra (login.microsoftonline.com)")
        assert "client secret" not in message
    else:
        assert "refused the app registration's credentials" in message


@pytest.mark.asyncio
async def test_tool_names_unreachable_entra(monkeypatch: pytest.MonkeyPatch) -> None:
    async def token(*_a: Any) -> tuple[None, str]:
        return None, azure.MINT_UNREACHABLE

    monkeypatch.setattr(azure, "arm_token", token)
    out = await _run(_tools(), "list_azure_subscriptions")
    assert "Could not reach Microsoft Entra" in out and "Route through" in out


@pytest.mark.asyncio
async def test_list_subscriptions(router: Any) -> None:
    router({("get", "/subscriptions"): {"value": [{"subscriptionId": SUB, "displayName": "Prod", "state": "Enabled"}]}})
    out = await _run(_tools(), "list_azure_subscriptions")
    assert "1 subscription(s)" in out and SUB in out and "Prod" in out


@pytest.mark.asyncio
async def test_list_resources_builds_kql_and_pages(router: Any) -> None:
    r = router(
        {
            ("post", "/providers/Microsoft.ResourceGraph/resources"): {
                "data": [VM_ROW],
                "totalRecords": 2,
                "$skipToken": "page2",
            }
        }
    )
    out = await _run(_tools(), "list_azure_resources", resource_type="microsoft.compute/virtualmachines", count=1)
    assert "web-01" in out and "env=prod" in out and "skip_token=page2" in out
    body = r.calls[0][2]["json"]
    assert "type =~ 'microsoft.compute/virtualmachines'" in body["query"]
    assert body["options"]["$top"] == 1


@pytest.mark.asyncio
async def test_get_resource_resolves_api_version(router: Any) -> None:
    r = router(
        {
            ("get", f"/subscriptions/{SUB}/providers/Microsoft.Compute"): {
                "resourceTypes": [
                    {
                        "resourceType": "virtualMachines",
                        "apiVersions": ["2024-07-01", "2024-03-01", "2025-01-01-preview"],
                    }
                ]
            },
            ("get", VM): VM_ROW,
        }
    )
    out = await _run(_tools(), "get_azure_resource", resource_id=VM)
    assert "web-01" in out
    assert r.calls[-1][2]["params"]["api-version"] == "2024-07-01"


@pytest.mark.asyncio
async def test_tags_merge_body(router: Any) -> None:
    path = f"{VM}/providers/Microsoft.Resources/tags/default"
    r = router({("patch", path): {"properties": {"tags": {"owner": "secops"}}}})
    out = await _run(_tools(), "set_azure_resource_tags", resource_id=VM, tags="owner=secops")
    assert "Tags set" in out
    assert r.calls[0][2]["json"] == {"operation": "Merge", "properties": {"tags": {"owner": "secops"}}}
    assert "retry_statuses" not in r.calls[0][2]


@pytest.mark.asyncio
async def test_stop_vm_deallocates_and_refuses_non_vm(router: Any) -> None:
    router({("post", f"{VM}/deallocate"): (202, {})})
    tools = _tools()
    assert "accepted" in await _run(tools, "stop_azure_vm", resource_id=VM)
    assert "virtual machine" in await _run(tools, "stop_azure_vm", resource_id=DISK)


@pytest.mark.asyncio
async def test_isolate_writes_deny_rules(router: Any) -> None:
    r = router(
        {
            ("put", f"{NSG}/securityRules/isolate-deny-in"): {},
            ("put", f"{NSG}/securityRules/isolate-deny-out"): {},
        }
    )
    out = await _run(_tools(), "isolate_azure_nsg", nsg_id=NSG)
    assert "isolate-deny-in, isolate-deny-out" in out
    props = r.calls[0][2]["json"]["properties"]
    assert props["access"] == "Deny" and props["direction"] == "Inbound"
