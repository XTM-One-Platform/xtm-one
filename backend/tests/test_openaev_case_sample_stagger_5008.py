# SPDX-License-Identifier: Apache-2.0
"""A CTEM case sample launch runs the executor concurrency check and honours stagger_seconds (xtm-one #5008).

#4997 refused a sample copy that piles implant injects on an asset only a one-action executor
serves, unless ``stagger_seconds`` spaces them. A sample of a case's own validation scenario
(``case_id``, or resolved by ``_case_of_scenario``) runs in place (#4934) and skipped both: it now
refuses on the same ``WARN executor_concurrency`` line before any write, and with
``stagger_seconds`` the launch sees the staggered delays and the case scenario gets its own delays
back once the simulation is created. HTTP is mocked.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.services import ctem_copy_simulation
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
MDE = {"executor_name": "Microsoft Defender for Endpoint", "executor_type": "openaev_mde_executor"}
MDE_ONLY = [{"agent_executor": MDE, "agent_active": True, "agent_deployment_mode": "service"}]
IMPLANT = {
    "injector_contract_id": "c-implant",
    "injector_contract_platforms": ["Windows"],
    "injector_contract_needs_executor": True,
}
N = 22


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"{}"

    def json(self) -> Any:
        return self._data


def _inject(i: int) -> dict[str, Any]:
    return {
        "inject_id": f"i{i:02d}",
        "inject_title": f"Technique {i:02d}",
        "inject_injector_contract": {"injector_contract_id": "c-implant"},
        "inject_content": {},
        "inject_teams": [],
        "inject_assets": [],
        "inject_asset_groups": [{"asset_group_id": "group-g"}],
        "inject_tags": [],
        "inject_enabled": True,
        "inject_depends_duration": 0,
        "inject_expectations": [{"expectation_type": "PREVENTION"}],
    }


class _OpenAEV:
    """Case scenario s1: 22 deciding implant injects at delay 0; the launch records the delays it sees."""

    def __init__(self) -> None:
        self.injects = {r["inject_id"]: r for r in (_inject(i) for i in range(N))}
        self.original = copy.deepcopy(self.injects)
        self.writes: list[str] = []
        self.created: list[str] = []
        self.delays_at_launch: list[int] | None = None

    async def api(self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        parts = path.strip("/").split("/")
        if method == "post" and path.endswith("/exercise/running"):
            self.delays_at_launch = [r["inject_depends_duration"] for r in self.injects.values()]
            return _Resp({"simulation_id": f"sim-of-{parts[2]}"}), None
        if method == "post" and len(parts) == 3 and parts[1] == "scenarios":
            self.created.append(path)
            return _Resp({"scenario_id": "copy"}), None
        if method == "get" and path.startswith("/api/exercises/"):
            return _Resp({"exercise_name": "Run", "exercise_status": "RUNNING"}), None
        if method == "get" and path.startswith("/api/endpoints/"):
            return _Resp({"asset_id": parts[2], "endpoint_platform": "Windows", "asset_agents": MDE_ONLY}), None
        if method == "get" and path.startswith("/api/injector_contracts/"):
            return _Resp(IMPLANT), None
        if method == "get" and len(parts) == 4:
            return _Resp(list(copy.deepcopy(self.injects).values())), None
        if method == "get" and len(parts) == 5:
            return _Resp(copy.deepcopy(self.injects[parts[4]])), None
        if method == "put" and len(parts) == 5:
            self.writes.append(path)
            body = kw["json"]
            stored = self.injects[parts[4]]
            stored["inject_assets"] = [{"asset_id": a} for a in body["inject_assets"]]
            stored["inject_asset_groups"] = [{"asset_group_id": g} for g in body["inject_asset_groups"]]
            stored["inject_depends_duration"] = body["inject_depends_duration"]
            return _Resp(stored), None
        if method == "put":
            self.writes.append(path)
            return _Resp({}), None
        return _Resp({}), None

    def delays(self) -> list[int]:
        return [r["inject_depends_duration"] for r in self.injects.values()]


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


@pytest.mark.parametrize("arguments", [{"case_id": "case-1"}, {}], ids=["case_id", "case-of-scenario"])
async def test_a_case_sample_on_one_mde_only_asset_is_refused_with_the_line(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    fake = _OpenAEV()
    _owners(monkeypatch, ["case-1"])
    answer = await _launch(fake, monkeypatch, arguments)
    assert "Case validation refused: WARN executor_concurrency: 22 implant injects" in answer
    assert "stagger_seconds" in answer and "Nothing was changed or launched" in answer
    assert fake.delays_at_launch is None and fake.writes == [] and fake.created == []
    assert fake.injects == fake.original


@pytest.mark.parametrize("arguments", [{"case_id": "case-1"}, {}], ids=["case_id", "case-of-scenario"])
async def test_stagger_seconds_spaces_the_case_launch_and_restores_the_delays(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    fake = _OpenAEV()
    _owners(monkeypatch, ["case-1"])
    answer = await _launch(fake, monkeypatch, {**arguments, "stagger_seconds": 600})
    assert fake.created == []  # in place, never a copy
    assert fake.delays_at_launch is not None
    assert sorted(fake.delays_at_launch) == list(range(0, 600 * N, 600))
    assert fake.delays() == [0] * N  # the case scenario's own delays are back
    assert "Staggered for this launch (stagger_seconds=600): 22 implant inject(s) start 0 to 12600 s" in answer
    assert "Delays restored after the staggered launch: 21 inject(s)" in answer
    assert "WARN executor_concurrency" not in answer


async def test_a_failed_delay_restore_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV()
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
    answer = await _launch(fake, monkeypatch, {"case_id": "case-1", "stagger_seconds": 600})
    assert "Delay restore after the staggered launch FAILED for 1 inject(s): i01 (back to 0 s: HTTP 500)" in answer


PERSONAS = Path(__file__).resolve().parents[1] / "app/agents/seed_data/agent_persona"


@pytest.mark.parametrize("name", ["ctem-threat-response-orchestrator.md", "ctem-vuln-prioritization-orchestrator.md"])
def test_the_ctem_personas_say_a_case_launch_is_refused_too(name: str) -> None:
    text = (PERSONAS / name).read_text(encoding="utf-8")
    assert "a sample copy is refused until" not in text
    assert "a copy or a case launch alike, is refused until `stagger_seconds` is passed" in text
