# SPDX-License-Identifier: Apache-2.0
"""A payload cleanup never deletes a folder a concurrent inject still uses (xtm-one #4900).

The Scenario Creator wired 20 injects at delay 0 on one asset group; three of
the new payloads cleaned up the whole shared working folder recursively while
others wrote their markers into subfolders of it. The scenario healthcheck now
names such a pair as ``ERROR overlapping_cleanup``, and the Payload Builder
skill gives every payload its own folder.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.integrations.providers.openaev._common import (
    command_paths,
    overlapping_cleanup_roots,
    recursive_cleanup_roots,
)
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
SEED = Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data"
WRITE_B = "New-Item -ItemType Directory -Force -Path C:\\X\\b | Out-Null; 'x' | Out-File C:\\X\\b\\marker.txt"


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


def _contract(command: str, cleanup: str = "") -> dict[str, Any]:
    payload = {
        "payload_id": "p",
        "command_content": command,
        "payload_cleanup_command": cleanup or None,
        "payload_prerequisites": [],
        "payload_arguments": [],
    }
    return {"injector_contract_id": "c", "injector_contract_content": "{}", "injector_contract_payload": payload}


def _row(inject_id: str, title: str, contract: str, *, delay: int = 0, group: str = "g1", **extra: Any) -> dict:
    return {
        "inject_id": inject_id,
        "inject_title": title,
        "inject_injector_contract": contract,
        "inject_depends_duration": delay,
        "inject_asset_groups": [group],
        **extra,
    }


async def _healthcheck(monkeypatch: pytest.MonkeyPatch, rows: list[dict], contracts: dict[str, dict]) -> str:
    async def fake(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> tuple[_Resp, None]:
        if path == "/api/scenarios/s1/healthchecks":
            return _Resp([]), None
        if path == "/api/scenarios/s1/injects":
            return _Resp(rows), None
        if path.startswith("/api/injector_contracts/"):
            return _Resp(contracts[path.rsplit("/", 1)[-1]]), None
        raise AssertionError(path)

    monkeypatch.setattr(simulations, "_api", fake)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="h", name="manage_openaev_scenario", arguments={"action": "healthcheck", "scenario_id": "s1"})
    )
    assert not result.is_error, result.content
    return result.content


async def test_a_cleanup_of_the_shared_parent_is_named_with_both_injects(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row("ia", "Payload A", "ca"), _row("ib", "Payload B", "cb")]
    contracts = {
        "ca": _contract("'a' | Out-File C:\\X\\a.txt", cleanup="Remove-Item -Recurse -Force C:\\X"),
        "cb": _contract(WRITE_B, cleanup="Remove-Item -Recurse -Force C:\\X\\b"),
    }
    content = await _healthcheck(monkeypatch, rows, contracts)
    lines = [line for line in content.splitlines() if "overlapping_cleanup" in line]
    assert len(lines) == 1, content
    assert "inject ia (Payload A) cleans up c:\\x recursively" in lines[0]
    assert "inject ib (Payload B)" in lines[0]


async def test_a_cleanup_scoped_to_its_own_folder_adds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row("ia", "Payload A", "ca"), _row("ib", "Payload B", "cb")]
    contracts = {
        "ca": _contract("'a' | Out-File C:\\X\\a\\a.txt", cleanup="Remove-Item -Recurse -Force C:\\X\\a"),
        "cb": _contract(WRITE_B, cleanup="Remove-Item -Recurse -Force C:\\X\\b"),
    }
    assert "overlapping_cleanup" not in await _healthcheck(monkeypatch, rows, contracts)


@pytest.mark.parametrize(
    "b_row",
    [
        _row("ib", "Payload B", "cb", delay=600),
        _row("ib", "Payload B", "cb", group="g2"),
        _row("ib", "Payload B", "cb", inject_enabled=False),
    ],
    ids=["later-delay", "other-targets", "disabled"],
)
async def test_injects_that_cannot_run_side_by_side_add_nothing(monkeypatch: pytest.MonkeyPatch, b_row: dict) -> None:
    rows = [_row("ia", "Payload A", "ca"), b_row]
    contracts = {
        "ca": _contract("whoami", cleanup="Remove-Item -Recurse -Force C:\\X"),
        "cb": _contract(WRITE_B, cleanup="Remove-Item -Recurse -Force C:\\X\\b"),
    }
    assert "overlapping_cleanup" not in await _healthcheck(monkeypatch, rows, contracts)


@pytest.mark.parametrize(
    ("cleanup", "roots"),
    [
        ("Remove-Item -Recurse -Force C:\\ProgramData\\OpenAEV-Test", ["c:\\programdata\\openaev-test"]),
        ('Remove-Item -Path "C:\\X\\*" -Recurse -ErrorAction SilentlyContinue', ["c:\\x"]),
        ("rmdir /s /q %ProgramData%\\OpenAEV\\artifacts", ["c:\\programdata\\openaev\\artifacts"]),
        ("Remove-Item -Recurse -Force $env:ProgramData\\OpenAEV\\x", ["c:\\programdata\\openaev\\x"]),
        ("rmdir /s /q %TEMP%\\OpenAEV", ["%temp%\\openaev"]),
        ("rd /S /Q C:\\X", ["c:\\x"]),
        ("rm -rf /opt/openaev", ["\\opt\\openaev"]),
        ("del /s /q C:\\X", ["c:\\x"]),
        ("Remove-Item C:\\X\\a.txt -Force", []),
        ("del C:\\X\\a.txt", []),
        ("Remove-Item -Recurse -Force C:\\", []),
        ("sc delete XtmSvc", []),
    ],
)
def test_recursive_cleanup_roots(cleanup: str, roots: list[str]) -> None:
    assert recursive_cleanup_roots(cleanup) == roots


def test_a_root_overlaps_a_path_below_it_only() -> None:
    assert "c:\\x\\b\\marker.txt" in command_paths(WRITE_B)
    assert overlapping_cleanup_roots("Remove-Item -Recurse C:\\X", WRITE_B) == ["c:\\x"]
    assert overlapping_cleanup_roots("Remove-Item -Recurse C:\\X\\a", WRITE_B) == []
    assert overlapping_cleanup_roots("Remove-Item -Recurse C:\\XY", WRITE_B) == []


def test_both_spellings_of_a_machine_wide_folder_overlap() -> None:
    write = "'x' | Out-File C:\\ProgramData\\OpenAEV\\artifacts\\T1\\marker.txt"
    root = "c:\\programdata\\openaev\\artifacts"
    assert overlapping_cleanup_roots("rmdir /s /q %ProgramData%\\OpenAEV\\artifacts", write) == [root]
    write_env = "'x' | Out-File $env:ProgramData\\OpenAEV\\artifacts\\T1\\marker.txt"
    assert overlapping_cleanup_roots("Remove-Item -Recurse C:\\ProgramData\\OpenAEV\\artifacts", write_env) == [root]


def test_the_payload_builder_skill_states_the_per_payload_folder_rule() -> None:
    text = (SEED / "skill_content" / "openaev-payload-builder.md").read_text(encoding="utf-8")
    assert "One folder per payload" in text
    assert "NEVER removes recursively a parent folder shared" in text
    catalog = text.split("## 5b.", 1)[1].split("## 6.", 1)[0]
    shared = {"c:\\programdata\\openaev\\artifacts", "%programdata%\\openaev\\artifacts", "c:\\programdata\\openaev"}
    for line in re.findall(r"Cleanup: `([^`]+)`", catalog):
        assert not set(recursive_cleanup_roots(line)) & shared, line


def test_the_scenario_creator_reads_the_overlapping_cleanup_line() -> None:
    text = (SEED / "agent_persona" / "openaev-scenario-creator.md").read_text(encoding="utf-8")
    assert "ERROR overlapping_cleanup" in text
    assert "never share a working folder" in text
