# SPDX-License-Identifier: Apache-2.0
"""A sample that piles implant injects on an EDR-executor-only asset is warned before launch (xtm-one #4997).

The Microsoft Defender for Endpoint executor delivers one action per device at a time: 22 implant
injects at delay 0 on one such asset queue and hit the execution threshold. ``healthcheck`` and the
sample launch say so (``WARN executor_concurrency``); the sample launch is refused unless
``stagger_seconds`` spaces the copy's injects, the original scenario unchanged. A native OpenAEV
agent, or injects spread across assets, draw no line. HTTP is mocked.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.integrations.providers.openaev.simulations import (
    contract_needs_executor,
    executor_concurrency_lines,
    single_action_executors,
    staggered_delays,
)
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
MDE = {"executor_name": "Microsoft Defender for Endpoint", "executor_type": "openaev_mde_executor"}
NATIVE = {"executor_name": "OpenAEV Agent", "executor_type": "openaev_agent"}
MDE_ONLY = [{"agent_executor": MDE, "agent_active": True, "agent_deployment_mode": "service"}]
WITH_NATIVE = [*MDE_ONLY, {"agent_executor": NATIVE, "agent_active": True, "agent_deployment_mode": "service"}]
IMPLANT = {
    "injector_contract_id": "c-implant",
    "injector_contract_platforms": ["Windows"],
    "injector_contract_needs_executor": True,
}
N = 22


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


def _inject(i: int, assets: list[str] | None = None) -> dict[str, Any]:
    return {
        "inject_id": f"i{i:02d}",
        "inject_title": f"Technique {i:02d}",
        "inject_injector_contract": {"injector_contract_id": "c-implant"},
        "inject_content": {},
        "inject_teams": [],
        "inject_assets": [{"asset_id": a} for a in assets or []],
        "inject_asset_groups": [] if assets else [{"asset_group_id": "group-g"}],
        "inject_tags": [],
        "inject_enabled": True,
        "inject_depends_duration": 0,
    }


class _OpenAEV:
    """Scenario s1 with 22 implant injects at delay 0; a copy mints new ids."""

    def __init__(self, agents: dict[str, list[dict[str, Any]]], injects: list[dict[str, Any]] | None = None) -> None:
        rows = injects or [_inject(i) for i in range(N)]
        self.scenarios: dict[str, dict[str, dict[str, Any]]] = {"s1": {r["inject_id"]: r for r in rows}}
        self.original = copy.deepcopy(self.scenarios["s1"])
        self.agents = agents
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
        if method == "get" and path.endswith("/healthchecks"):
            return _Resp([]), None
        if method == "get" and path.startswith("/api/endpoints/"):
            return _Resp(
                {"asset_id": parts[2], "endpoint_platform": "Windows", "asset_agents": self.agents[parts[2]]}
            ), None
        if method == "get" and path.startswith("/api/asset_groups/"):
            return _Resp({"asset_group_assets": sorted(self.agents)}), None
        if method == "get" and path.startswith("/api/injector_contracts/"):
            return _Resp(IMPLANT), None
        if method == "get" and path.startswith("/api/payloads/"):
            return _Resp({"payload_id": "p", "command_content": "whoami", "payload_cleanup_command": None}), None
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
            return _Resp(list(self.scenarios[parts[2]].values())), None
        if method == "get" and len(parts) == 5:
            return _Resp(self.scenarios[parts[2]][parts[4]]), None
        if method == "put" and len(parts) == 5:
            body = kw["json"]
            stored = self.scenarios[parts[2]][parts[4]]
            stored["inject_assets"] = [{"asset_id": a} for a in body["inject_assets"]]
            stored["inject_asset_groups"] = [{"asset_group_id": g} for g in body["inject_asset_groups"]]
            stored["inject_depends_duration"] = body["inject_depends_duration"]
            return _Resp(stored), None
        raise AssertionError((method, path))

    def launched(self) -> bool:
        return any(c[1].endswith("/exercise/running") for c in self.calls)


async def _run(fake: _OpenAEV, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]) -> str:
    monkeypatch.setattr(simulations, "_api", fake.api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="c1", name="manage_openaev_scenario", arguments={"scenario_id": "s1", **arguments})
    )
    assert not result.is_error, result.content
    return result.content


def _get_json(fake: _OpenAEV) -> Any:
    async def get_json(path: str, action: str) -> tuple[Any, str | None]:
        resp, err = await fake.api("", {}, "get", path, action)
        return (resp.json() if resp is not None else None), err

    return get_json


# ── the pure rules ──────────────────────────────────────────────────────


def test_only_an_asset_served_by_one_action_executors_alone_is_flagged() -> None:
    assert single_action_executors(MDE_ONLY) == ["Microsoft Defender for Endpoint"]
    assert single_action_executors(WITH_NATIVE) == []
    assert single_action_executors([]) == []
    inactive_native = [*MDE_ONLY, {"agent_executor": NATIVE, "agent_active": False}]
    assert single_action_executors(inactive_native) == ["Microsoft Defender for Endpoint"]


def test_the_contract_says_whether_it_needs_an_executor() -> None:
    assert contract_needs_executor(IMPLANT) is True
    assert contract_needs_executor({"injector_contract_needs_executor": False}) is False
    assert contract_needs_executor({"injector_contract_payload": {"payload_id": "p"}}) is True
    assert contract_needs_executor({"injector_contract_id": "c"}) is None


def test_staggered_delays_keep_the_order_and_space_them() -> None:
    rows = [_inject(i) for i in range(N)]
    delays = staggered_delays(rows, 600)
    assert [delays[r["inject_id"]] for r in rows] == list(range(0, 600 * N, 600))
    spread = staggered_delays(
        [{"inject_id": "a", "inject_depends_duration": 0}, {"inject_id": "b", "inject_depends_duration": 3600}], 600
    )
    assert spread == {"a": 0, "b": 3600}


# ── the check: one MDE-only asset, a native agent, spread injects ───────


async def test_22_implant_injects_on_one_mde_only_asset_draw_the_line() -> None:
    fake = _OpenAEV({"h1": MDE_ONLY}, [_inject(i, ["h1"]) for i in range(N)])
    lines = await executor_concurrency_lines(_get_json(fake), list(fake.scenarios["s1"].values()))
    assert len(lines) == 1
    assert lines[0].startswith("WARN executor_concurrency: 22 implant injects at overlapping delays on asset h1")
    assert "Microsoft Defender for Endpoint" in lines[0] and "600 s" in lines[0]


async def test_a_native_agent_asset_gets_no_line() -> None:
    fake = _OpenAEV({"h1": WITH_NATIVE}, [_inject(i, ["h1"]) for i in range(N)])
    assert await executor_concurrency_lines(_get_json(fake), list(fake.scenarios["s1"].values())) == []


async def test_22_injects_across_11_assets_get_no_line() -> None:
    hosts = [f"h{n}" for n in range(11)]
    fake = _OpenAEV({h: MDE_ONLY for h in hosts}, [_inject(i, [hosts[i // 2]]) for i in range(N)])
    assert await executor_concurrency_lines(_get_json(fake), list(fake.scenarios["s1"].values())) == []


async def test_injects_already_staggered_get_no_line() -> None:
    rows = [{**_inject(i, ["h1"]), "inject_depends_duration": 600 * i} for i in range(N)]
    fake = _OpenAEV({"h1": MDE_ONLY}, rows)
    assert await executor_concurrency_lines(_get_json(fake), rows) == []


async def test_unread_agents_are_named_never_a_failure() -> None:
    fake = _OpenAEV({}, [_inject(i, ["h9"]) for i in range(N)])

    async def get_json(path: str, action: str) -> tuple[Any, str | None]:
        if path.startswith("/api/endpoints/"):
            return None, "404"
        return await _get_json(fake)(path, action)

    lines = await executor_concurrency_lines(get_json, list(fake.scenarios["s1"].values()))
    assert lines == ["Executor concurrency not checked on asset(s) h9: their agents could not be read."]


# ── healthcheck and the sample launch ───────────────────────────────────


async def test_the_healthcheck_carries_the_line(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV({"h1": MDE_ONLY}, [_inject(i, ["h1"]) for i in range(N)])
    content = await _run(fake, monkeypatch, {"action": "healthcheck"})
    assert "WARN executor_concurrency: 22 implant injects at overlapping delays on asset h1" in content


async def test_a_sample_on_one_mde_only_asset_is_refused_with_the_line(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV({"h1": MDE_ONLY})
    content = await _run(fake, monkeypatch, {"action": "launch", "asset_ids": ["h1"]})
    assert content.startswith("Sample launch refused: WARN executor_concurrency: 22 implant injects")
    assert "stagger_seconds" in content and "Nothing was launched" in content
    assert "copy" not in fake.scenarios and not fake.launched()
    assert fake.scenarios["s1"] == fake.original


async def test_stagger_seconds_spaces_the_copy_and_keeps_the_original(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV({"h1": MDE_ONLY})
    content = await _run(fake, monkeypatch, {"action": "launch", "asset_ids": ["h1"], "stagger_seconds": 600})
    delays = [i["inject_depends_duration"] for i in fake.scenarios["copy"].values()]
    assert sorted(delays) == list(range(0, 12601, 600))
    assert all(i["inject_assets"] == [{"asset_id": "h1"}] for i in fake.scenarios["copy"].values())
    assert fake.scenarios["s1"] == fake.original
    assert fake.launched()
    assert "Staggered on the copy only (stagger_seconds=600): 22 implant inject(s) now start 0 to 12600 s" in content


async def test_a_sample_on_a_native_agent_asset_launches_with_no_line(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV({"h1": WITH_NATIVE})
    content = await _run(fake, monkeypatch, {"action": "launch", "asset_ids": ["h1"]})
    assert fake.launched() and "executor_concurrency" not in content


async def test_a_sample_across_11_assets_launches_with_no_line(monkeypatch: pytest.MonkeyPatch) -> None:
    hosts = [f"h{n}" for n in range(11)]
    fake = _OpenAEV({h: MDE_ONLY for h in hosts}, [_inject(i, [hosts[i // 2]]) for i in range(N)])
    content = await _run(fake, monkeypatch, {"action": "launch", "inject_ids": [f"i{i:02d}" for i in range(N)]})
    assert fake.launched() and "executor_concurrency" not in content


async def test_a_stagger_out_of_range_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _OpenAEV({"h1": MDE_ONLY})
    content = await _run(fake, monkeypatch, {"action": "launch", "asset_ids": ["h1"], "stagger_seconds": -5})
    assert "stagger_seconds must be a whole number" in content and not fake.launched()


# ── the personas ────────────────────────────────────────────────────────

PERSONAS = Path(__file__).resolve().parents[1] / "app/agents/seed_data/agent_persona"


@pytest.mark.parametrize(
    "name",
    [
        "openaev-scenario-creator.md",
        "ctem-threat-response-orchestrator.md",
        "ctem-vuln-prioritization-orchestrator.md",
        "openaev-detection-desk-orchestrator.md",
    ],
)
def test_the_personas_name_the_executor_rule(name: str) -> None:
    text = (PERSONAS / name).read_text(encoding="utf-8")
    assert "executor_concurrency" in text and "native OpenAEV agent" in text
