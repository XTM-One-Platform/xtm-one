# SPDX-License-Identifier: Apache-2.0
"""``stagger_seconds`` on a scenario launch is an optional spacing tool, never required (xtm-one #5575).

0, the default, launches the injects as the scenario sets them. When set, the run injects (chained
ones excepted) start at least that many seconds apart: on a sample copy only the copy changes; on a
case launch (in place, #4934) the case scenario gets its own delays back once the simulation is
created. No launch is refused for lack of spacing. HTTP is mocked.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.integrations.providers.openaev.simulations import staggered_delays
from app.services.ctem.validation import copy_simulation as ctem_copy_simulation
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
AGENTS = [{"agent_executor": {"executor_type": "openaev_agent"}, "agent_active": True}]
CONTRACT = {"injector_contract_id": "c1", "injector_contract_platforms": ["Windows"]}
N = 22


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"{}"

    def json(self) -> Any:
        return self._data


def _inject(i: int, **extra: Any) -> dict[str, Any]:
    return {
        "inject_id": f"i{i:02d}",
        "inject_title": f"Technique {i:02d}",
        "inject_injector_contract": {"injector_contract_id": "c1"},
        "inject_content": {},
        "inject_teams": [],
        "inject_assets": [],
        "inject_asset_groups": [{"asset_group_id": "group-g"}],
        "inject_tags": [],
        "inject_enabled": True,
        "inject_depends_duration": 0,
        "inject_expectations": [{"expectation_type": "PREVENTION"}],
        **extra,
    }


class _OpenAEV:
    """Scenario s1 with N injects at delay 0; a copy mints new ids; the launch records the delays it sees."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        rows = rows or [_inject(i) for i in range(N)]
        self.scenarios: dict[str, dict[str, dict[str, Any]]] = {"s1": {r["inject_id"]: r for r in rows}}
        self.original = copy.deepcopy(self.scenarios["s1"])
        self.delays_at_launch: dict[str, list[int]] = {}
        self.launched: list[str] = []

    async def api(self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        parts = path.strip("/").split("/")
        if method == "post" and path.endswith("/exercise/running"):
            sid = parts[2]
            self.launched.append(sid)
            self.delays_at_launch[sid] = [r["inject_depends_duration"] for r in self.scenarios[sid].values()]
            return _Resp({"simulation_id": f"sim-of-{sid}"}), None
        if method == "get" and path.startswith("/api/exercises/"):
            return _Resp({"exercise_name": "Run", "exercise_status": "RUNNING"}), None
        if method == "get" and path.endswith("/healthchecks"):
            return _Resp([]), None
        if method == "get" and path.startswith("/api/endpoints/"):
            return _Resp({"asset_id": parts[2], "endpoint_platform": "Windows", "asset_agents": AGENTS}), None
        if method == "get" and path.startswith("/api/asset_groups/"):
            return _Resp({"asset_group_assets": ["h1"]}), None
        if method == "get" and path.startswith("/api/injector_contracts/"):
            return _Resp(CONTRACT), None
        if method == "put" and len(parts) == 3:  # the copy's rename
            return _Resp({}), None
        if method == "post" and path.endswith("/search"):
            return _Resp({"content": []}), None
        if method == "post" and len(parts) == 3:  # duplicate: OpenAEV mints new inject ids
            self.scenarios["copy"] = {
                f"copy-{k}": {**copy.deepcopy(v), "inject_id": f"copy-{k}"} for k, v in self.scenarios[parts[2]].items()
            }
            return _Resp({"scenario_id": "copy"}), None
        if method == "get" and len(parts) == 3:
            return _Resp({"scenario_id": parts[2], "scenario_name": "Coverage"}), None
        if method == "get" and len(parts) == 4:
            return _Resp(list(copy.deepcopy(self.scenarios[parts[2]]).values())), None
        if method == "get" and len(parts) == 5:
            return _Resp(copy.deepcopy(self.scenarios[parts[2]][parts[4]])), None
        if method == "put" and len(parts) == 5:
            body = kw["json"]
            stored = self.scenarios[parts[2]][parts[4]]
            stored["inject_assets"] = [{"asset_id": a} for a in body["inject_assets"]]
            stored["inject_asset_groups"] = [{"asset_group_id": g} for g in body["inject_asset_groups"]]
            stored["inject_depends_duration"] = body["inject_depends_duration"]
            return _Resp(stored), None
        return _Resp({}), None

    def delays(self, sid: str) -> list[int]:
        return [r["inject_depends_duration"] for r in self.scenarios[sid].values()]


async def _launch(fake: _OpenAEV, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]) -> str:
    monkeypatch.setattr(simulations, "_api", fake.api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(
            id="c1",
            name="manage_openaev_scenario",
            arguments={"action": "launch", "scenario_id": "s1", "asset_ids": ["h1"], **arguments},
        )
    )
    assert not result.is_error, result.content
    return result.content


def _owners(monkeypatch: pytest.MonkeyPatch, cases: list[str]) -> None:
    async def launching(scenario_id: str) -> list[str]:
        return list(cases) if scenario_id == "s1" else []

    monkeypatch.setattr(ctem_copy_simulation, "launching_cases", launching)


# ── the pure rule ───────────────────────────────────────────────────────


def test_staggered_delays_keep_the_order_and_space_them() -> None:
    rows = [_inject(i) for i in range(N)]
    delays = staggered_delays(rows, 100)
    assert [delays[r["inject_id"]] for r in rows] == list(range(0, 100 * N, 100))
    spread = staggered_delays(
        [{"inject_id": "a", "inject_depends_duration": 0}, {"inject_id": "b", "inject_depends_duration": 3600}], 100
    )
    assert spread == {"a": 0, "b": 3600}


# ── a sample copy ───────────────────────────────────────────────────────


async def test_a_sample_launch_runs_at_the_scenario_delays_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    _owners(monkeypatch, [])
    content = await _launch(fake, monkeypatch, {})
    assert fake.launched == ["copy"]
    assert fake.delays_at_launch["copy"] == [0] * N
    assert "refused" not in content and "Spaced" not in content


async def test_stagger_seconds_spaces_the_copy_and_keeps_the_original(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    _owners(monkeypatch, [])
    content = await _launch(fake, monkeypatch, {"stagger_seconds": 100})
    assert sorted(fake.delays_at_launch["copy"]) == list(range(0, 100 * N, 100))
    assert fake.scenarios["s1"] == fake.original
    assert "Spaced on the copy only (stagger_seconds=100): 22 inject(s) now start 0 to 2100 s" in content


async def test_a_chained_inject_is_never_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_inject(i) for i in range(3)] + [_inject(3, inject_depends_on=[{"inject_parent_id": "i00"}])]
    fake = _OpenAEV(rows)
    _owners(monkeypatch, [])
    content = await _launch(fake, monkeypatch, {"stagger_seconds": 100})
    assert fake.scenarios["copy"]["copy-i03"]["inject_depends_duration"] == 0
    assert sorted(fake.delays_at_launch["copy"]) == [0, 0, 100, 200]
    assert "Not spaced (their delay counts from a parent inject): i03." in content


async def test_a_stagger_out_of_range_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    _owners(monkeypatch, [])
    content = await _launch(fake, monkeypatch, {"stagger_seconds": -5})
    assert "stagger_seconds must be a whole number" in content and not fake.launched


# ── a case launch, in place ─────────────────────────────────────────────


@pytest.mark.parametrize("arguments", [{"case_id": "case-1"}, {}], ids=["case_id", "case-of-scenario"])
async def test_stagger_seconds_spaces_the_case_launch_and_restores_the_delays(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    fake = _OpenAEV()
    _owners(monkeypatch, ["case-1"])
    content = await _launch(fake, monkeypatch, {**arguments, "stagger_seconds": 100})
    assert fake.launched == ["s1"]  # in place, never a copy
    assert sorted(fake.delays_at_launch["s1"]) == list(range(0, 100 * N, 100))
    assert fake.delays("s1") == [0] * N  # the case scenario's own delays are back
    assert "Spaced for this launch (stagger_seconds=100): 22 inject(s) start 0 to 2100 s" in content
    assert "Delays restored after the spaced launch: 21 inject(s)" in content


async def test_a_case_launch_without_stagger_keeps_the_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    _owners(monkeypatch, ["case-1"])
    content = await _launch(fake, monkeypatch, {"case_id": "case-1"})
    assert fake.delays_at_launch["s1"] == [0] * N
    assert "Spaced" not in content and "Delays restored" not in content


async def test_a_failed_delay_restore_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
    _owners(monkeypatch, ["case-1"])
    launched = False
    real = fake.api

    async def api(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        nonlocal launched
        if path.endswith("/exercise/running"):
            launched = True
        if launched and method == "put" and path.endswith("/injects/i01"):
            return None, "HTTP 500"
        return await real(base_url, headers, method, path, action, **kw)

    fake.api = api  # type: ignore[method-assign]
    content = await _launch(fake, monkeypatch, {"case_id": "case-1", "stagger_seconds": 100})
    assert "Delay restore after the spaced launch FAILED for 1 inject(s): i01 (back to 0 s: HTTP 500)" in content
