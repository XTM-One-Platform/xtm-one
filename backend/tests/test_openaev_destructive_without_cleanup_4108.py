# SPDX-License-Identifier: Apache-2.0
"""A destructive inject without cleanup is never wired enabled as-is (xtm-one #4108).

The Scenario Creator added a ``sc create ... start= auto`` action and a
``net user guest /active:yes`` action, both without a cleanup command, enabled
to a weekly scenario. ``add_openaev_inject_to_scenario`` now reads the
contract's payload and creates such an inject disabled unless the caller passes
``allow_destructive_without_cleanup``; the scenario healthcheck names an enabled
one as an ERROR so the launch approval shows it.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.integrations.providers.openaev._common import (
    destructive_command_markers,
    destructive_without_cleanup,
)
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
SERVICE = "sc create XtmSvc binPath= C:\\Windows\\Temp\\x.exe start= auto"
GUEST = "net user guest /active:yes"


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


def _contract(command: str, cleanup: str = "", embed_command: bool = True) -> dict[str, Any]:
    payload: dict[str, Any] = {"payload_id": "p1", "payload_name": "Persist"}
    if embed_command:
        payload["command_content"] = command
        payload["payload_cleanup_command"] = cleanup or None
    return {"injector_contract_id": "c1", "injector_contract_content": "{}", "injector_contract_payload": payload}


class _OpenAEV:
    """The create route stores what it gets; the activation route records the switch."""

    def __init__(self, contract: dict[str, Any], payload: dict[str, Any] | None = None) -> None:
        self.contract = contract
        self.payload = payload
        self.calls: list[dict[str, Any]] = []
        self.stored: dict[str, Any] = {}

    async def __call__(
        self, client: Any, method: str, url: str, provider: str, action: str, *, json: Any = None, **kw: Any
    ) -> tuple[_Resp | None, str | None]:
        self.calls.append({"method": method, "url": url, "json": json})
        if method == "get" and "/api/injector_contracts/" in url:
            return _Resp(self.contract), None
        if method == "get" and "/api/payloads/" in url:
            return _Resp(self.payload or {}), None
        if method == "post" and url.endswith("/api/scenarios/s1/injects"):
            self.stored = {**(json or {}), "inject_id": "i1", "inject_asset_groups": [], "inject_assets": []}
            self.stored.setdefault("inject_enabled", True)
            return _Resp(self.stored), None
        if method == "put" and url.endswith("/activation"):
            self.stored["inject_enabled"] = (json or {}).get("inject_enabled")
            return _Resp(self.stored), None
        return _Resp(self.stored), None


async def _add(monkeypatch: pytest.MonkeyPatch, api: _OpenAEV, **extra: Any) -> str:
    from app.integrations.providers.openaev import core

    monkeypatch.setattr(core, "scoped_safe_request", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    args = {
        "scenario_id": "s1",
        "title": "Service persistence",
        "injector_contract_id": "c1",
        "content": '{"expectations": [{"expectation_type": "PREVENTION"}]}',
        **extra,
    }
    result = await executor.execute_tool(ToolCall(id="c", name="add_openaev_inject_to_scenario", arguments=args))
    assert not result.is_error, result.content
    return result.content


async def test_destructive_payload_without_cleanup_is_created_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV(_contract(SERVICE))
    content = await _add(monkeypatch, api)
    post = next(c for c in api.calls if c["method"] == "post")
    assert post["json"]["inject_enabled"] is False
    assert api.stored["inject_enabled"] is False
    assert "Created disabled: destructive without cleanup" in content
    assert "sc create" in content


async def test_same_payload_with_cleanup_is_created_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV(_contract(SERVICE, cleanup="sc delete XtmSvc"))
    content = await _add(monkeypatch, api)
    post = next(c for c in api.calls if c["method"] == "post")
    assert "inject_enabled" not in post["json"]
    assert api.stored["inject_enabled"] is True
    assert "disabled" not in content.lower()


async def test_cleanup_read_from_the_payload_when_the_contract_omits_it(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV(_contract(GUEST, embed_command=False), payload={"command_content": GUEST})
    content = await _add(monkeypatch, api)
    assert any("/api/payloads/p1" in c["url"] for c in api.calls)
    assert api.stored["inject_enabled"] is False
    assert "net user /active:yes" in content


async def test_explicit_override_keeps_it_enabled_with_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV(_contract(SERVICE))
    content = await _add(monkeypatch, api, allow_destructive_without_cleanup=True)
    assert api.stored["inject_enabled"] is True
    assert "Warning: enabled although its payload runs sc create" in content


async def test_a_disable_the_create_ignored_is_written_through_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    class _IgnoresEnabled(_OpenAEV):
        async def __call__(
            self, client: Any, method: str, url: str, provider: str, action: str, **kw: Any
        ) -> tuple[_Resp | None, str | None]:
            if method == "post" and url.endswith("/api/scenarios/s1/injects"):
                kw["json"] = {**(kw.get("json") or {}), "inject_enabled": True}
            return await super().__call__(client, method, url, provider, action, **kw)

    api = _IgnoresEnabled(_contract(SERVICE))
    await _add(monkeypatch, api)
    puts = [c for c in api.calls if c["method"] == "put" and c["url"].endswith("/injects/i1/activation")]
    assert puts and puts[0]["json"] == {"inject_enabled": False}
    assert api.stored["inject_enabled"] is False


def test_the_pattern_list_is_conservative() -> None:
    assert destructive_command_markers(SERVICE) == ["sc create"]
    assert destructive_command_markers(GUEST) == ["net user /active:yes"]
    assert destructive_command_markers("net user bob P@ss /add") == ["net user /add"]
    assert destructive_command_markers('schtasks /create /tn x /tr "c:\\x.exe"') == ["schtasks /create"]
    assert destructive_command_markers("reg add HKLM\\Software\\X /v y /d z") == ["reg add"]
    assert destructive_command_markers("New-Service -Name x -BinaryPathName y") == ["New-Service"]
    assert destructive_command_markers("Set-LocalUser -Name Guest -Enabled $true") == ["Set-LocalUser -Enabled"]
    for read_only in ("sc query", "schtasks /query", "net user", "reg query HKLM\\x", "Get-Service", "whoami"):
        assert destructive_command_markers(read_only) == [], read_only
    assert destructive_without_cleanup({"command_content": SERVICE, "payload_cleanup_command": "sc delete x"}) == []
    assert destructive_without_cleanup(None) == []


def _healthcheck_api(rows: list[dict[str, Any]], contracts: dict[str, dict[str, Any]]) -> Any:
    async def fake(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> tuple[_Resp, None]:
        if path == "/api/scenarios/s1/healthchecks":
            return _Resp([]), None
        if path == "/api/scenarios/s1/injects":
            return _Resp(rows), None
        if path.startswith("/api/injector_contracts/"):
            return _Resp(contracts[path.rsplit("/", 1)[-1]]), None
        raise AssertionError(path)

    return fake


async def _healthcheck(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], contracts: dict[str, dict[str, Any]]
) -> str:
    monkeypatch.setattr(simulations, "_api", _healthcheck_api(rows, contracts))
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="h", name="manage_openaev_scenario", arguments={"action": "healthcheck", "scenario_id": "s1"})
    )
    assert not result.is_error, result.content
    return result.content


async def test_healthcheck_names_an_enabled_destructive_inject_without_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list[dict[str, Any]] = [
        {"inject_id": "i1", "inject_title": "Service persistence", "inject_injector_contract": "c1"},
        {"inject_id": "i2", "inject_title": "Guest on", "inject_injector_contract": "c2", "inject_enabled": False},
        {"inject_id": "i3", "inject_title": "Clean service", "inject_injector_contract": "c3"},
    ]
    contracts = {
        "c1": _contract(SERVICE),
        "c2": _contract(GUEST),
        "c3": _contract(SERVICE, cleanup="sc delete XtmSvc"),
    }
    content = await _healthcheck(monkeypatch, rows, contracts)
    assert "ERROR destructive_without_cleanup: inject i1 (Service persistence)" in content
    assert "i2 (Guest on)" not in content
    assert "i3 (Clean service)" not in content


async def test_healthcheck_without_destructive_inject_adds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list[dict[str, Any]] = [{"inject_id": "i3", "inject_title": "Clean", "inject_injector_contract": "c3"}]
    content = await _healthcheck(monkeypatch, rows, {"c3": _contract("whoami")})
    assert "ERROR" not in content
