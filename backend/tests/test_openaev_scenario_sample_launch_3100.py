# SPDX-License-Identifier: Apache-2.0
"""A sample launch runs only the approved injects, never across platforms (#3100).

``manage_openaev_scenario`` ``launch`` with ``asset_ids`` used to retarget every
inject of the copy onto the sampled assets, a Windows-only check onto a macOS
host included. With ``inject_ids`` the copy keeps only those injects; an inject
whose injector contract does not run on the sampled assets' platforms is
refused when named and left out of the copy otherwise, never retargeted. The
original scenario is unchanged in every case. HTTP is mocked.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.integrations.providers.openaev.simulations import platform_mismatches
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
MAC = "asset-mac"
CONTRACTS = {"c-win": ["Windows"], "c-mac": ["MacOS"], "c-any": []}


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


def _inject(inject_id: str, title: str, contract: str, enabled: bool = True) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": title,
        "inject_injector_contract": {"injector_contract_id": contract},
        "inject_content": {"command": "whoami"},
        "inject_teams": [],
        "inject_assets": [],
        "inject_asset_groups": [{"asset_group_id": "group-g"}],
        "inject_tags": [],
        "inject_enabled": enabled,
        "inject_depends_duration": 0,
    }


class _OpenAEV:
    """A scenario s1 with a Windows, a macOS and a disabled inject; a copy mints new ids."""

    def __init__(self, extra: list[dict[str, Any]] | None = None) -> None:
        injects = [
            _inject("win", "Windows check", "c-win"),
            _inject("mac", "macOS check", "c-mac"),
            _inject("off", "Disabled check", "c-any", enabled=False),
            *(extra or []),
        ]
        self.scenarios: dict[str, dict[str, dict[str, Any]]] = {"s1": {i["inject_id"]: i for i in injects}}
        self.original = copy.deepcopy(self.scenarios["s1"])
        self.calls: list[tuple[str, str]] = []

    async def api(
        self, base_url: str, headers: dict[str, str], method: str, path: str, action: str, **kw: Any
    ) -> tuple[_Resp | None, str | None]:
        self.calls.append((method, path))
        parts = path.strip("/").split("/")
        if method == "post" and path.endswith("/exercise/running"):
            return _Resp({"simulation_id": f"sim-of-{parts[2]}"}), None
        if method == "get" and path.startswith("/api/exercises/"):
            return _Resp({"exercise_name": "Run", "exercise_status": "RUNNING"}), None
        if method == "get" and path.startswith("/api/endpoints/"):
            return _Resp({"asset_id": parts[2], "endpoint_platform": "MacOS"}), None
        if method == "get" and path.startswith("/api/injector_contracts/"):
            return _Resp({"injector_contract_id": parts[2], "injector_contract_platforms": CONTRACTS[parts[2]]}), None
        if method == "post" and len(parts) == 3:  # duplicate: OpenAEV mints new inject ids
            self.scenarios["copy"] = {
                f"copy-{k}": {**copy.deepcopy(v), "inject_id": f"copy-{k}"} for k, v in self.scenarios[parts[2]].items()
            }
            return _Resp({"scenario_id": "copy"}), None
        if method == "delete" and len(parts) == 3:
            self.scenarios.pop(parts[2], None)
            return _Resp({}), None
        if method == "delete" and len(parts) == 5:
            self.scenarios[parts[2]].pop(parts[4])
            return _Resp({}), None
        if method == "get" and len(parts) == 4:
            return _Resp(list(self.scenarios[parts[2]].values())), None
        if method == "get" and len(parts) == 5:
            return _Resp(self.scenarios[parts[2]][parts[4]]), None
        if method == "put" and len(parts) == 5:
            body = kw["json"]
            stored = self.scenarios[parts[2]][parts[4]]
            stored["inject_assets"] = [{"asset_id": a} for a in body["inject_assets"]]
            stored["inject_asset_groups"] = [{"asset_group_id": g} for g in body["inject_asset_groups"]]
            return _Resp(stored), None
        raise AssertionError((method, path))

    def launched(self) -> bool:
        return any(c[1].endswith("/exercise/running") for c in self.calls)


async def _launch(arguments: dict[str, Any]) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(
            id="c1", name="manage_openaev_scenario", arguments={"action": "launch", "scenario_id": "s1", **arguments}
        )
    )
    assert not result.is_error, result.content
    return result.content


@pytest.fixture
def aev(monkeypatch: pytest.MonkeyPatch) -> _OpenAEV:
    fake = _OpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    return fake


async def test_the_approved_inject_alone_runs_on_the_sampled_asset(aev: _OpenAEV) -> None:
    content = await _launch({"asset_ids": [MAC], "inject_ids": ["mac"]})

    assert list(aev.scenarios["copy"]) == ["copy-mac"]
    assert aev.scenarios["copy"]["copy-mac"]["inject_assets"] == [{"asset_id": MAC}]
    assert ("post", "/api/scenarios/copy/exercise/running") in aev.calls
    assert aev.scenarios["s1"] == aev.original
    assert "Injects the copy runs (1)" in content
    assert "copy-mac (copy of mac) macOS check, platforms: MacOS" in content


async def test_an_approved_inject_of_another_platform_is_refused_before_any_copy(aev: _OpenAEV) -> None:
    content = await _launch({"asset_ids": [MAC], "inject_ids": ["win"]})

    assert "copy" not in aev.scenarios
    assert not [c for c in aev.calls if c[0] in ("post", "put", "delete")]
    assert "Sample launch refused" in content and "Nothing was launched" in content
    assert "never retargeted across platforms" in content and "win (Windows check)" in content
    assert aev.scenarios["s1"] == aev.original


async def test_without_inject_ids_the_other_platform_is_left_out_not_retargeted(aev: _OpenAEV) -> None:
    content = await _launch({"asset_ids": [MAC]})

    assert list(aev.scenarios["copy"]) == ["copy-mac"]
    assert not [c for c in aev.calls if c[0] == "put" and c[1].endswith("/copy-win")]
    assert "Left out of the copy, never retargeted across platforms" in content
    assert "win (Windows check): its contract runs on Windows, not on asset-mac (MacOS)" in content
    assert aev.launched()
    assert aev.scenarios["s1"] == aev.original


async def test_a_disabled_inject_stays_disabled(aev: _OpenAEV) -> None:
    content = await _launch({"asset_ids": [MAC], "inject_ids": ["off"]})

    assert "copy" not in aev.scenarios and not aev.launched()
    assert "are disabled and stay disabled" in content


async def test_an_unknown_inject_is_refused(aev: _OpenAEV) -> None:
    content = await _launch({"inject_ids": ["nope"]})

    assert "copy" not in aev.scenarios and not aev.launched()
    assert "nope are not injects of scenario s1" in content


async def test_inject_ids_alone_keep_the_scenario_targets(aev: _OpenAEV) -> None:
    content = await _launch({"inject_ids": ["win"]})

    assert list(aev.scenarios["copy"]) == ["copy-win"]
    assert not [c for c in aev.calls if c[0] == "put"]
    assert "runs 1 inject(s) on the scenario's own targets" in content


async def test_an_empty_inject_list_launches_nothing(aev: _OpenAEV) -> None:
    content = await _launch({"asset_ids": [MAC], "inject_ids": []})

    assert aev.calls == [] and "Nothing was launched" in content


async def test_no_compatible_inject_refuses_and_creates_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    fake.scenarios["s1"].pop("mac")
    monkeypatch.setattr(simulations, "_api", fake.api)
    content = await _launch({"asset_ids": [MAC]})

    assert "copy" not in fake.scenarios and not fake.launched()
    assert "no enabled inject of the scenario runs on the sampled assets' platforms" in content


def test_platform_match() -> None:
    assert platform_mismatches([], {"a": "MacOS"}) == []
    assert platform_mismatches(["MacOS"], {"a": "macos"}) == []
    assert platform_mismatches(["Windows"], {"a": "MacOS", "b": "Windows"}) == ["a"]
    assert platform_mismatches(["Windows"], {"a": ""}) == ["a"]
