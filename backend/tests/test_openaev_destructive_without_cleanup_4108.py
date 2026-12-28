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
    read_contract_payload,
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
        payload["payload_prerequisites"] = []
        payload["payload_arguments"] = []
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

    async def no_versions(*args: Any, **kw: Any) -> tuple[None, str]:
        return None, "HTTP 404"

    monkeypatch.setattr(core, "scoped_safe_request", api)
    monkeypatch.setattr(core, "_api", no_versions)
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


# xtm-one #4652: a file written outside temp is destructive too.
EXPAND = (
    'expand -f:* "C:\\Users\\Public\\Music\\go4.cab" "\\\\#{HOSTNAME}\\c$\\programdata\\microsoft\\drm"\n'
    'dir "\\\\#{HOSTNAME}\\c$\\programdata\\microsoft\\drm"'
)


def test_an_expand_to_an_admin_share_is_flagged() -> None:
    assert destructive_command_markers(EXPAND) == ["expand outside temp"]


def test_the_same_expand_to_temp_is_not_flagged() -> None:
    for dest in ("%TEMP%\\drm", "C:\\Windows\\Temp\\drm", "$env:TEMP\\drm", "%TMP%"):
        command = f'expand -f:* "C:\\Users\\Public\\Music\\go4.cab" "{dest}"'
        assert destructive_command_markers(command) == [], dest


def test_read_only_listing_is_not_flagged() -> None:
    assert destructive_command_markers('dir "\\\\#{HOSTNAME}\\c$\\programdata\\microsoft\\drm"') == []
    assert destructive_command_markers("dir C:\\ProgramData") == []


@pytest.mark.parametrize(
    ("command", "marker"),
    [
        ("copy C:\\Users\\Public\\x.dll C:\\ProgramData\\x.dll", "copy outside temp"),
        ("xcopy /y x.dll C:\\ProgramData\\", "xcopy outside temp"),
        ("robocopy C:\\src C:\\ProgramData\\dst x.dll", "robocopy outside temp"),
        ("move x.dll \\\\host\\c$\\Windows\\x.dll", "move outside temp"),
        ("Copy-Item -Path x.dll -Destination C:\\ProgramData\\x.dll", "Copy-Item outside temp"),
        ("Move-Item x.dll $env:APPDATA\\x.dll", "Move-Item outside temp"),
        ("New-Item -ItemType File -Path C:\\ProgramData\\flag.txt", "New-Item outside temp"),
        ("Set-Content -Path C:\\ProgramData\\flag.txt -Value 1", "Set-Content outside temp"),
        ("'x' | Out-File C:\\Users\\Public\\flag.txt", "Out-File outside temp"),
        ("Add-Content C:\\ProgramData\\log.txt 'x'", "Add-Content outside temp"),
        ("'x' | Out-File -Encoding utf8 C:\\ProgramData\\x.txt", "Out-File outside temp"),
        ("Set-Content -Value 1 C:\\ProgramData\\flag.txt", "Set-Content outside temp"),
        ("Add-Content -Force -Encoding ascii C:\\ProgramData\\log.txt 'x'", "Add-Content outside temp"),
        ("certutil -urlcache -f http://h/x.exe C:\\ProgramData\\x.exe", "certutil outside temp"),
        ("Invoke-WebRequest -Uri http://h/x -OutFile C:\\ProgramData\\x.exe", "Invoke-WebRequest outside temp"),
        ("iwr http://h/x -OutFile %PUBLIC%\\x.exe", "iwr outside temp"),
        ("curl -o /usr/local/bin/x http://h/x", "curl outside temp"),
        ("wget -O /opt/x http://h/x", "wget outside temp"),
        ("cp /tmp/x /etc/cron.d/x", "cp outside temp"),
        ("mv x /usr/bin/x", "mv outside temp"),
        ("echo x | tee /etc/profile.d/x.sh", "tee outside temp"),
        ("echo x > /etc/motd", "> outside temp"),
        ('powershell -c "Copy-Item x.dll C:\\ProgramData\\x.dll"', "Copy-Item outside temp"),
    ],
)
def test_file_writes_outside_temp_are_flagged(command: str, marker: str) -> None:
    assert destructive_command_markers(command) == [marker]


@pytest.mark.parametrize(
    "command",
    [
        "copy x.dll %TEMP%\\x.dll",
        "Copy-Item x.dll -Destination $env:TEMP\\x.dll",
        "certutil -urlcache -f http://h/x.exe C:\\Windows\\Temp\\x.exe",
        "Invoke-WebRequest http://h/x -OutFile $env:TMP\\x.exe",
        "curl -o /tmp/x http://h/x",
        "wget -O /var/tmp/x http://h/x",
        "cp a /tmp/b",
        "echo x > /tmp/out.txt",
        "whoami > nul",
        "ls -la 2>/dev/null",
        "copy a.txt b.txt",
        "curl http://h/x",
        "certutil -hashfile C:\\Windows\\System32\\cmd.exe",
        "Get-Content C:\\ProgramData\\x.txt",
        "cmd /c whoami 2>&1",
    ],
)
def test_temp_relative_and_read_only_commands_are_not_flagged(command: str) -> None:
    assert destructive_command_markers(command) == [], command


def test_a_file_write_with_a_cleanup_command_returns_nothing() -> None:
    assert destructive_without_cleanup({"command_content": EXPAND, "payload_cleanup_command": "rmdir /s /q x"}) == []
    assert destructive_without_cleanup({"command_content": EXPAND}) == ["expand outside temp"]


async def test_healthcheck_names_an_enabled_file_write_inject_without_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list[dict[str, Any]] = [
        {"inject_id": "i1", "inject_title": "Expand cab", "inject_injector_contract": "c1"},
        {"inject_id": "i2", "inject_title": "Expand to temp", "inject_injector_contract": "c2"},
    ]
    contracts = {"c1": _contract(EXPAND), "c2": _contract("expand -f:* x.cab %TEMP%\\drm")}
    content = await _healthcheck(monkeypatch, rows, contracts)
    assert "ERROR destructive_without_cleanup: inject i1 (Expand cab)" in content
    assert "expand outside temp" in content
    assert "i2 (Expand to temp)" not in content


async def test_a_file_write_payload_without_cleanup_is_created_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV(_contract(EXPAND))
    content = await _add(monkeypatch, api)
    post = next(c for c in api.calls if c["method"] == "post")
    assert post["json"]["inject_enabled"] is False
    assert api.stored["inject_enabled"] is False
    assert "expand outside temp" in content


# xtm-one #7077: a prerequisite's get command changes the endpoint as the command does.
WRITE_SCRIPT = "@('@echo off', 'dir') | Set-Content -Encoding ASCII -Path \"C:\\ProgramData\\Vendor\\run.bat\""
DOWNLOAD = 'Invoke-WebRequest http://h/a.zip -OutFile "C:\\Tools\\a.zip"'


def _payload(get_command: str, command: str = 'dir "#{file}"', cleanup: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "payload_id": "p1",
        "payload_name": "Prepared",
        "command_content": command,
        "payload_cleanup_command": cleanup or None,
        "payload_prerequisites": [{"executor": "psh", "check_command": "", "get_command": get_command}],
        "payload_arguments": [],
        **extra,
    }


def _wrapped(payload: dict[str, Any]) -> dict[str, Any]:
    return {"injector_contract_id": "c1", "injector_contract_content": "{}", "injector_contract_payload": payload}


def _argument(default: str | None, kind: str = "text") -> list[dict[str, Any]]:
    return [{"key": "file", "type": kind, "default_value": default}]


def test_a_prerequisite_write_without_cleanup_is_flagged() -> None:
    assert destructive_without_cleanup(_payload(WRITE_SCRIPT)) == ["Set-Content outside temp"]
    assert destructive_without_cleanup(_payload(WRITE_SCRIPT, cleanup="del x")) == []
    assert destructive_without_cleanup(_payload("iwr http://h/x -OutFile C:\\Windows\\Temp\\x.exe")) == []


def test_a_check_command_is_not_a_change() -> None:
    prerequisites = [{"executor": "psh", "check_command": WRITE_SCRIPT, "get_command": None}]
    assert destructive_without_cleanup(_payload("", payload_prerequisites=prerequisites)) == []


@pytest.mark.parametrize("prerequisites", [[], None, "text", [None, "text", {}]])
def test_no_usable_prerequisite_leaves_the_command_alone_to_decide(prerequisites: Any) -> None:
    assert destructive_without_cleanup(_payload("", payload_prerequisites=prerequisites)) == []
    assert destructive_without_cleanup(_payload("", SERVICE, payload_prerequisites=prerequisites)) == ["sc create"]


def test_each_marker_is_returned_once() -> None:
    prerequisites = [{"get_command": SERVICE}, {"get_command": SERVICE}, {"get_command": WRITE_SCRIPT}]
    payload = _payload("", SERVICE, payload_prerequisites=prerequisites)
    assert destructive_without_cleanup(payload) == ["sc create", "Set-Content outside temp"]


@pytest.mark.parametrize("write", ['Set-Content -Path "#{file}" -Value 1', "Set-Content -Path #{file} -Value 1"])
def test_a_path_given_as_an_argument_is_read_from_its_default(write: str) -> None:
    for payload in (_payload(write), _payload("", write)):
        for persistent in ("C:\\ProgramData\\x.txt", "C:\\Program Files\\x.txt"):
            payload["payload_arguments"] = _argument(persistent)
            assert destructive_without_cleanup(payload) == ["Set-Content outside temp"], persistent
        payload["payload_arguments"] = _argument("%TEMP%\\x.txt")
        assert destructive_without_cleanup(payload) == []


def test_a_default_with_a_space_stays_one_argument() -> None:
    payload = _payload("copy x.dll #{file}", payload_arguments=_argument("C:\\Program Files\\x.dll"))
    assert destructive_without_cleanup(payload) == ["copy outside temp"]


def test_a_value_the_payload_does_not_give_is_never_guessed() -> None:
    write = 'Set-Content -Path "#{file}" -Value 1'
    for arguments in ([], None, _argument(None), _argument(""), _argument("C:\\x.txt", "document")):
        assert destructive_without_cleanup(_payload(write, payload_arguments=arguments)) == []


async def test_healthcheck_names_the_prerequisite_and_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list[dict[str, Any]] = [
        {"inject_id": "i1", "inject_title": "Prepared", "inject_injector_contract": "c1"},
        {"inject_id": "i2", "inject_title": "Both", "inject_injector_contract": "c2"},
        {"inject_id": "i3", "inject_title": "Off", "inject_injector_contract": "c1", "inject_enabled": False},
    ]
    contracts = {"c1": _wrapped(_payload(WRITE_SCRIPT)), "c2": _wrapped(_payload(DOWNLOAD, SERVICE))}
    methods: list[str] = []
    api = _healthcheck_api(rows, contracts)

    async def recorded(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        methods.append(method)
        return await api(base_url, headers, method, path, action, **kw)

    monkeypatch.setattr(simulations, "_api", recorded)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="h", name="manage_openaev_scenario", arguments={"action": "healthcheck", "scenario_id": "s1"})
    )
    assert not result.is_error, result.content
    assert (
        "ERROR destructive_without_cleanup: inject i1 (Prepared) is enabled and its payload's prerequisite "
        "runs Set-Content outside temp with no cleanup command"
    ) in result.content
    assert (
        "inject i2 (Both) is enabled and its payload runs sc create and its prerequisite "
        "runs Invoke-WebRequest outside temp with no cleanup command"
    ) in result.content
    assert "i3 (Off)" not in result.content
    # An inject that already exists is named, never disabled.
    assert set(methods) == {"get"}


@pytest.mark.parametrize("get_command", [WRITE_SCRIPT, DOWNLOAD])
async def test_a_prerequisite_change_is_created_disabled(monkeypatch: pytest.MonkeyPatch, get_command: str) -> None:
    api = _OpenAEV(_wrapped(_payload(get_command)))
    content = await _add(monkeypatch, api)
    assert next(c for c in api.calls if c["method"] == "post")["json"]["inject_enabled"] is False
    assert "Created disabled: destructive without cleanup (its payload's prerequisite runs " in content


async def test_the_override_enables_a_prerequisite_change_with_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _OpenAEV(_wrapped(_payload(DOWNLOAD)))
    content = await _add(monkeypatch, api, allow_destructive_without_cleanup=True)
    assert "inject_enabled" not in next(c for c in api.calls if c["method"] == "post")["json"]
    assert api.stored["inject_enabled"] is True
    assert not [c for c in api.calls if c["url"].endswith("/activation")]
    assert "Warning: enabled although its payload's prerequisite runs Invoke-WebRequest outside temp" in content


@pytest.mark.parametrize("missing", ["payload_prerequisites", "payload_arguments"])
async def test_an_embedded_payload_missing_a_field_is_read_once_per_contract(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    full = _payload('Set-Content -Path "#{file}"', payload_arguments=_argument("C:\\ProgramData\\x.txt"))
    contract = _wrapped({k: v for k, v in full.items() if k != missing})
    rows = [{"inject_id": f"i{n}", "inject_title": "Prepared", "inject_injector_contract": "c1"} for n in range(1, 4)]
    reads: list[str] = []
    api = _healthcheck_api(rows, {"c1": contract})

    async def with_payloads(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        if path == "/api/payloads/p1":
            reads.append(path)
            return _Resp(full), None
        return await api(base_url, headers, method, path, action, **kw)

    monkeypatch.setattr(simulations, "_api", with_payloads)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="h", name="manage_openaev_scenario", arguments={"action": "healthcheck", "scenario_id": "s1"})
    )
    assert result.content.count("ERROR destructive_without_cleanup") == 3
    assert reads == ["/api/payloads/p1"]


async def test_an_incomplete_payload_that_cannot_be_read_is_never_a_clean_answer() -> None:
    async def refused(path: str, action: str) -> tuple[Any, str | None]:
        return None, "HTTP 500"

    def embedded(command: str, cleanup: str | None = None) -> dict[str, Any]:
        return _wrapped({"payload_id": "p1", "command_content": command, "payload_cleanup_command": cleanup})

    # Nothing seen yet: not checked. A change already seen: still reported. A cleanup: no read needed.
    assert await read_contract_payload(refused, "c1", embedded("whoami")) == (None, "HTTP 500")
    payload, err = await read_contract_payload(refused, "c1", embedded(SERVICE))
    assert err is None and destructive_without_cleanup(payload) == ["sc create"]
    payload, err = await read_contract_payload(refused, "c1", embedded(SERVICE, "sc delete XtmSvc"))
    assert err is None and destructive_without_cleanup(payload) == []
