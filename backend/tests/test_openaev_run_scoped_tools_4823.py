"""OpenAEV autonomous-run tools outside an autonomous run (xtm-one #4823).

A Scenario Creator run (or any OpenAEV-bound run that is not an attack-path
cycle) carries no OpenAEV autonomous run id, so the run-scoped tools are
withheld from it; the attack-path cycle keeps them. When one is still called
with an id that is not an autonomous run, the 404 names the missing run instead
of the generic four-causes text.
"""

from __future__ import annotations

import inspect

import httpx
import pytest
from app.integrations.http import format_http_error
from app.integrations.providers.openaev import autonomous as auto_tools
from app.services.builtin_tools import strip_openaev_run_scoped_tools
from app.services.persistent_memory import (in_autonomous_run_context,
                                            reset_autonomous_run_context,
                                            set_autonomous_run_context)
from app.tools.base import CallableToolExecutor, ToolCall, ToolDefinition

_RUN_SCOPED = {
    "record_openaev_event",
    "update_openaev_run_status",
    "consume_openaev_directives",
    "author_openaev_attack_path_step",
    "update_openaev_attack_path_step",
    "delete_openaev_attack_path_step",
    "evaluate_openaev_attack_path",
    "read_openaev_attack_path_state",
    "promote_openaev_finding_to_asset",
    "ensure_openaev_target_team",
    "get_openaev_run_scope",
    "set_openaev_run_scope",
}


def _openaev_surface() -> list[ToolDefinition]:
    """The tools an OpenAEV binding offers: the autonomous set plus ordinary ones."""
    defs = auto_tools.register("https://oaev.example", {}, CallableToolExecutor())
    others = ["manage_openaev_threat_arsenal", "search_openaev_findings", "manage_openaev_scenario"]
    return defs + [
        ToolDefinition(name=name, description="x", input_schema={"type": "object", "properties": {}}) for name in others
    ]


def _offered(tools: list[ToolDefinition]) -> set[str]:
    """The narrowing run_agent_chat applies by execution context."""
    if not in_autonomous_run_context():
        tools = strip_openaev_run_scoped_tools(tools)
    return {t.name for t in tools}


def test_a_scenario_build_run_gets_no_run_scoped_tool() -> None:
    offered = _offered(_openaev_surface())
    assert not offered & _RUN_SCOPED
    # The run-independent tools stay: capability resolution, the arsenal, scenarios.
    assert {"resolve_openaev_capabilities", "manage_openaev_threat_arsenal", "manage_openaev_scenario"} <= offered


def test_an_attack_path_cycle_keeps_every_run_scoped_tool() -> None:
    token = set_autonomous_run_context()
    try:
        offered = _offered(_openaev_surface())
    finally:
        reset_autonomous_run_context(token)
    assert offered >= _RUN_SCOPED


def test_a_suffixed_multi_instance_variant_is_withheld_too() -> None:
    tools = [
        ToolDefinition(name=f"{name}__acme", description="x", input_schema={"type": "object", "properties": {}})
        for name in sorted(_RUN_SCOPED)
    ]
    assert strip_openaev_run_scoped_tools(tools) == []


def test_run_agent_chat_narrows_by_execution_context() -> None:
    from app.services import agent_chat

    src = inspect.getsource(agent_chat)
    assert "strip_openaev_run_scoped_tools(narrowed)" in src
    assert "_in_autonomous_cycle = _autonomous_marker()" in src


def _not_found(action: str) -> str:
    """The text ``_api`` returns on a 404, built from a real response (with the annotation)."""
    request = httpx.Request("POST", "https://oaev.example/api/autonomous-runs/r-xtm/events")
    err = format_http_error(httpx.Response(404, request=request, text="Not Found"), "OpenAEV", action)
    return f"{err} In OpenAEV a 404 can mean four different things."


@pytest.mark.asyncio
async def test_record_event_names_the_missing_autonomous_run(monkeypatch) -> None:
    async def fake_api(base_url, headers, method, path, action, **kwargs):
        assert path == "/api/autonomous-runs/r-xtm/events"
        return None, _not_found(action)

    monkeypatch.setattr(auto_tools, "_api", fake_api)
    executor = CallableToolExecutor()
    auto_tools.register("https://oaev.example", {}, executor)
    result = await executor.execute_tool(
        ToolCall(id="1", name="record_openaev_event", arguments={"run_id": "r-xtm", "type": "DECISION", "title": "x"})
    )
    assert result.content == (
        "No OpenAEV autonomous run r-xtm: this tool only works inside an autonomous "
        "attack-path run; nothing was recorded."
    )


@pytest.mark.asyncio
async def test_a_step_404_keeps_the_generic_text(monkeypatch) -> None:
    generic = _not_found("delete attack path step")

    async def fake_api(base_url, headers, method, path, action, **kwargs):
        return None, generic

    monkeypatch.setattr(auto_tools, "_api", fake_api)
    resp, err = await auto_tools._run_api("b", {}, "delete", "/api/autonomous-runs/r1/attack-path/steps/s1", "x")
    assert resp is None
    assert err == generic
