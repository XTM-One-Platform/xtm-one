# SPDX-License-Identifier: Apache-2.0
"""A user-session technique on a target only a service-mode agent reaches is not conclusive (xtm-one #4933).

T1113 Screen Capture or T1115 Clipboard Data run by an EDR executor as SYSTEM in session 0 find no
desktop and fail ("The handle is invalid"), whatever the defense does. The plan, the pre-launch check
and the result read name such an inject "not conclusive: needs a session-mode agent", never a failed
execution; an asset with an active session-mode agent gets no flag, and other techniques never do.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.integrations.providers.openaev import build_tools, simulations
from app.integrations.providers.openaev._common import (
    USER_SESSION_TECHNIQUES,
    inject_technique_ids,
    session_context_gap,
    session_context_lines,
    user_session_techniques,
)
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
MDE = {"executor_name": "Microsoft Defender", "executor_type": "openaev_microsoft_defender"}
AGENT = {"executor_name": "OpenAEV Agent", "executor_type": "openaev_agent"}
SERVICE_ONLY = [{"agent_executor": MDE, "agent_active": True, "agent_deployment_mode": "service"}]
WITH_SESSION = [*SERVICE_ONLY, {"agent_executor": AGENT, "agent_active": True, "agent_deployment_mode": "session"}]


def _plan(agents: list[dict[str, Any]]) -> dict[str, str]:
    """The flag of each inject of a T1113 + T1059 plan on one asset with *agents*."""
    return {tid: session_context_gap([tid], agents) for tid in ("T1113", "T1059")}


# ── the pure rule ───────────────────────────────────────────────────────


def test_a_service_only_asset_flags_t1113_and_not_t1059() -> None:
    plan = _plan(SERVICE_ONLY)
    assert plan["T1113"].startswith("not conclusive: needs a session-mode agent")
    assert "T1113" in plan["T1113"] and "service" in plan["T1113"]
    assert plan["T1059"] == ""


def test_an_extra_active_session_agent_clears_the_flag() -> None:
    assert _plan(WITH_SESSION) == {"T1113": "", "T1059": ""}


def test_an_inactive_session_agent_does_not_count() -> None:
    agents = [*SERVICE_ONLY, {"agent_executor": AGENT, "agent_active": False, "agent_deployment_mode": "session"}]
    assert session_context_gap(["T1115"], agents).startswith("not conclusive")


def test_an_asset_with_no_agent_is_flagged() -> None:
    assert "no agent" in session_context_gap(["T1125"], [])


def test_the_list_holds_the_issue_techniques() -> None:
    assert {"T1113", "T1115", "T1056.001", "T1123", "T1125", "T1010"} <= USER_SESSION_TECHNIQUES
    assert user_session_techniques(["t1113", "T1059", "T1113", None]) == ["T1113"]
    assert user_session_techniques(None) == []


def test_techniques_read_from_the_inject_then_its_contract() -> None:
    row = {"inject_attack_patterns": [{"attack_pattern_external_id": "T1115"}]}
    contract = {"injector_contract_attack_patterns_external_id": ["T1113"]}
    assert inject_technique_ids(row, contract) == ["T1115", "T1113"]
    assert inject_technique_ids({"inject_injector_contract": contract}) == ["T1113"]


def test_the_scenario_creator_step_names_the_rule() -> None:
    persona = Path(__file__).resolve().parents[1] / "app/agents/seed_data/agent_persona/openaev-scenario-creator.md"
    step = persona.read_text(encoding="utf-8").split("3. **Target assets**", 1)[1].split("\n", 1)[0]
    assert "T1113" in step and "deployment session" in step
    assert "not conclusive: needs a session-mode agent" in step


# ── the pre-launch check and the result read ────────────────────────────


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


ROWS: list[dict[str, Any]] = [
    {"inject_id": "i1", "inject_title": "Screen capture", "inject_injector_contract": "c1", "inject_assets": ["h1"]},
    {"inject_id": "i2", "inject_title": "PowerShell", "inject_injector_contract": "c2", "inject_assets": ["h1"]},
    {
        "inject_id": "i3",
        "inject_title": "Clipboard",
        "inject_injector_contract": "c3",
        "inject_asset_groups": ["g1"],
    },
]
CONTRACTS: dict[str, dict[str, Any]] = {
    "c1": {"injector_contract_id": "c1", "injector_contract_attack_patterns_external_id": ["T1113"]},
    "c2": {"injector_contract_id": "c2", "injector_contract_attack_patterns_external_id": ["T1059"]},
    "c3": {"injector_contract_id": "c3", "injector_contract_attack_patterns_external_id": ["T1115"]},
}


def _world(agents: dict[str, list[dict[str, Any]]]) -> Any:
    async def get_json(path: str, action: str) -> tuple[Any, str | None]:
        if path.startswith("/api/injector_contracts/"):
            return CONTRACTS[path.rsplit("/", 1)[-1]], None
        if path == "/api/asset_groups/g1":
            return {"asset_group_id": "g1", "asset_group_assets": ["h2"], "asset_group_dynamic_assets": []}, None
        if path.startswith("/api/endpoints/"):
            asset = path.rsplit("/", 1)[-1]
            return {"asset_id": asset, "asset_agents": agents[asset]}, None
        return None, f"unexpected {path}"

    return get_json


async def test_the_pre_launch_lines_name_the_inject_the_asset_and_the_reason() -> None:
    lines = await session_context_lines(_world({"h1": SERVICE_ONLY, "h2": WITH_SESSION}), ROWS)
    assert len(lines) == 1
    assert lines[0].startswith("NOT CONCLUSIVE session_context: inject i1 (Screen capture) on asset(s) h1")
    assert "needs a session-mode agent" in lines[0] and "T1113" in lines[0]


async def test_a_group_member_reached_only_in_service_mode_is_flagged_too() -> None:
    lines = await session_context_lines(_world({"h1": WITH_SESSION, "h2": SERVICE_ONLY}), ROWS)
    assert [line.split(" on asset")[0] for line in lines] == ["NOT CONCLUSIVE session_context: inject i3 (Clipboard)"]


async def test_a_result_read_says_it_is_not_a_failed_execution() -> None:
    lines = await session_context_lines(_world({"h1": SERVICE_ONLY, "h2": WITH_SESSION}), ROWS, when="results")
    assert "not a failed execution" in lines[0]


async def test_a_disabled_inject_and_unread_agents() -> None:
    rows = [{**ROWS[0], "inject_enabled": False}, {**ROWS[0], "inject_id": "i4", "inject_assets": ["h9"]}]

    async def get_json(path: str, action: str) -> tuple[Any, str | None]:
        if path.startswith("/api/injector_contracts/"):
            return CONTRACTS["c1"], None
        return None, "404"

    lines = await session_context_lines(get_json, rows)
    assert lines == [
        "Session context not checked for inject i4 (Screen capture) on asset(s) h9: their agents could not be read."
    ]


async def test_the_scenario_healthcheck_carries_the_line(monkeypatch: pytest.MonkeyPatch) -> None:
    agents = {"h1": SERVICE_ONLY, "h2": WITH_SESSION}
    contracts = {
        k: {
            **v,
            "injector_contract_payload": {
                "payload_id": "p",
                "command_content": "id",
                "payload_cleanup_command": None,
                "payload_prerequisites": [],
                "payload_arguments": [],
            },
        }
        for k, v in CONTRACTS.items()
    }

    async def fake(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> tuple[Any, Any]:
        if path == "/api/scenarios/s1/healthchecks":
            return _Resp([]), None
        if path == "/api/scenarios/s1/injects":
            return _Resp(ROWS), None
        if path.startswith("/api/injector_contracts/"):
            return _Resp(contracts[path.rsplit("/", 1)[-1]]), None
        if path == "/api/asset_groups/g1":
            return _Resp({"asset_group_assets": ["h2"]}), None
        if path.startswith("/api/endpoints/"):
            return _Resp({"asset_agents": agents[path.rsplit("/", 1)[-1]]}), None
        raise AssertionError(path)

    monkeypatch.setattr(simulations, "_api", fake)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="h", name="manage_openaev_scenario", arguments={"action": "healthcheck", "scenario_id": "s1"})
    )
    assert not result.is_error, result.content
    assert "NOT CONCLUSIVE session_context: inject i1 (Screen capture) on asset(s) h1" in result.content
    assert "i2 (PowerShell)" not in result.content


async def test_the_simulation_results_say_not_conclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    agents = {"h1": SERVICE_ONLY, "h2": WITH_SESSION}

    async def fake(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> tuple[Any, Any]:
        if path == "/api/exercises/x1/results":
            return _Resp(
                [{"type": "PREVENTION", "avgResult": "FAILED", "distribution": [{"id": "FAILED", "value": 1}]}]
            ), None
        if path == "/api/exercises/x1/injects":
            return _Resp(ROWS), None
        if path.startswith("/api/injector_contracts/"):
            return _Resp(CONTRACTS[path.rsplit("/", 1)[-1]]), None
        if path == "/api/asset_groups/g1":
            return _Resp({"asset_group_assets": ["h2"]}), None
        if path.startswith("/api/endpoints/"):
            return _Resp({"asset_agents": agents[path.rsplit("/", 1)[-1]]}), None
        raise AssertionError(path)

    monkeypatch.setattr(simulations, "_api", fake)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(id="r", name="manage_openaev_simulation", arguments={"action": "results", "exercise_id": "x1"})
    )
    assert not result.is_error, result.content
    assert "NOT CONCLUSIVE session_context: inject i1 (Screen capture) on asset(s) h1" in result.content
    assert "not a failed execution" in result.content
