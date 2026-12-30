"""Intune device read and list show the Entra device id and the MACs (#6396).

``intune_get_device`` and ``intune_list_devices`` print ``azureADDeviceId``,
``wiFiMacAddress`` and ``ethernetMacAddress``, "not reported" when Graph
returns them null or empty, and both requests name them in ``$select``:
Graph leaves ``wiFiMacAddress`` null in a managedDevices response unless
``$select`` asks for it.

The tools run for real against a fake Graph served through
``httpx.MockTransport``: ``safe_request`` and ``AutoRefreshClient`` are the
production code paths.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.integrations.providers import intune
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

DEVICES_PATH = "/v1.0/deviceManagement/managedDevices"

REPORTED: dict[str, Any] = {
    "id": "d-mac-01",
    "deviceName": "MBP-FILI-0042",
    "operatingSystem": "macOS",
    "osVersion": "15.2",
    "azureADDeviceId": "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
    "wiFiMacAddress": "a1b2c3d4e5f6",
    "ethernetMacAddress": "0a1b2c3d4e5f",
}

UNREPORTED: dict[str, Any] = {
    "id": "d-mac-02",
    "deviceName": "MBP-FILI-0043",
    "operatingSystem": "macOS",
    "azureADDeviceId": None,
    "wiFiMacAddress": None,
    "ethernetMacAddress": "",
}

IDENTITY_FIELDS = ("azureADDeviceId", "wiFiMacAddress", "ethernetMacAddress")


class FakeGraph:
    def __init__(self, devices: list[dict[str, Any]]) -> None:
        self.devices = devices
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == DEVICES_PATH:
            return httpx.Response(200, json={"value": self.devices})
        device_id = path.rsplit("/", 1)[-1]
        for device in self.devices:
            if device["id"] == device_id:
                return httpx.Response(200, json=device)
        return httpx.Response(404, json={"error": {"code": "NotFound", "message": "not found"}})


def _install(monkeypatch: pytest.MonkeyPatch, devices: list[dict[str, Any]]) -> FakeGraph:
    fake = FakeGraph(devices)
    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(fake)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return fake


async def _call(name: str, **arguments: Any) -> ToolResult:
    executor = CallableToolExecutor()
    intune.build_tools("tok", executor)
    return await executor.execute_tool(ToolCall(id="c1", name=name, arguments=arguments))


def _selected(request: httpx.Request) -> set[str]:
    return set(request.url.params.get("$select", "").split(","))


@pytest.mark.asyncio
async def test_get_device_prints_the_entra_device_id_and_the_macs(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _install(monkeypatch, [REPORTED])

    result = await _call("intune_get_device", device_id="d-mac-01")

    assert not result.is_error
    assert (
        "Entra device id: 0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0 | Wi-Fi MAC: a1b2c3d4e5f6 | Ethernet MAC: 0a1b2c3d4e5f"
    ) in result.content
    assert set(IDENTITY_FIELDS) <= _selected(graph.requests[-1])


@pytest.mark.asyncio
async def test_list_devices_prints_the_entra_device_id_and_the_macs(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _install(monkeypatch, [REPORTED])

    result = await _call("intune_list_devices")

    assert not result.is_error
    assert "Entra device id: 0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0" in result.content
    assert "Wi-Fi MAC: a1b2c3d4e5f6" in result.content
    assert "Ethernet MAC: 0a1b2c3d4e5f" in result.content
    assert set(IDENTITY_FIELDS) <= _selected(graph.requests[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["intune_get_device", "intune_list_devices"])
async def test_null_or_empty_identity_fields_read_not_reported(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    _install(monkeypatch, [UNREPORTED])
    arguments = {"device_id": "d-mac-02"} if tool == "intune_get_device" else {}

    result = await _call(tool, **arguments)

    assert not result.is_error
    assert "Entra device id: not reported | Wi-Fi MAC: not reported | Ethernet MAC: not reported" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["intune_get_device", "intune_list_devices"])
async def test_intunes_own_id_is_not_shown_as_the_entra_device_id(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    """#7442: Intune answers its own record id in ``azureADDeviceId`` for some devices."""
    _install(monkeypatch, [{**REPORTED, "azureADDeviceId": "D-MAC-01"}])
    arguments = {"device_id": "d-mac-01"} if tool == "intune_get_device" else {}

    result = await _call(tool, **arguments)

    assert "Entra device id: unknown (Intune returned its own device ID) | Wi-Fi MAC: a1b2c3d4e5f6" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["intune_get_device", "intune_list_devices"])
async def test_select_names_every_property_the_formatter_prints(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    graph = _install(monkeypatch, [REPORTED])
    arguments = {"device_id": "d-mac-01"} if tool == "intune_get_device" else {}

    await _call(tool, **arguments)

    printed = {
        "id",
        "deviceName",
        "operatingSystem",
        "osVersion",
        "manufacturer",
        "model",
        "serialNumber",
        "complianceState",
        "managementAgent",
        "userPrincipalName",
        "enrolledDateTime",
        "lastSyncDateTime",
        *IDENTITY_FIELDS,
    }
    assert _selected(graph.requests[-1]) == printed
