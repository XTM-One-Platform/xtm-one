"""A turn that gets only a read-only part of the platform tools is told so, by name (#6513).

An A2A partner's task and a caller with no account get the agent builder's read
half and none of the platform insights, fleet, flow or ROI tools. What the agent
carries and the turn leaves out is withheld with its reason: ``load_tools`` and a
call never answer "not enabled for this agent" about a group the agent carries.
"""

from __future__ import annotations

import uuid

import pytest

from app.a2a.partner_scope import PLATFORM_TOOLS_WITHHELD_REASON, PartnerPrincipal, partner_task_scope
from app.services.agent_chat import (
    _NO_ACCOUNT_WITHHELD_REASON,
    _add_platform_builder_tools,
    _builtin_groups_withheld,
)
from app.services.builtin_tool_groups import builtin_on_demand_groups
from app.services.builtin_tool_wiring import builtin_wiring_keys
from app.services.code_interpreter import callable_builtin_tool_ids
from app.tools.base import CompositeToolExecutor, ScopedToolExecutor, ToolCall
from app.tools.tool_gating import build_tool_gate

USER = "0b0e7a52-6f0f-4b52-9d5c-0c1c6b1c7a11"
AGENT = "5d1f0c8e-1b1a-4c2e-8a44-3f0a5f6f2b22"
PARTNER = PartnerPrincipal(exposure_id=uuid.UUID(AGENT), client_id="partner-1")
GROUPS = ["platform", "platform_insights", "files"]


def _wired(user_id: str) -> CompositeToolExecutor:
    composite = CompositeToolExecutor()
    _add_platform_builder_tools(
        composite,
        None,  # type: ignore[arg-type]
        user_id,
        builtin_wiring_keys(GROUPS, None),
        caller_is_admin=True,
        agent_id=AGENT,
    )
    return composite


def _capabilities(user_id: str) -> list[str]:
    return callable_builtin_tool_ids(GROUPS, withheld=_builtin_groups_withheld(user_id))


async def _assert_told_why(composite: CompositeToolExecutor, reason: str) -> None:
    gate = build_tool_gate(
        composite.all_tools,
        enabled=True,
        min_tools=1,
        on_demand=builtin_on_demand_groups(),
        withheld=composite.withheld,
    )
    assert gate is not None
    found = gate.describe_search(gate.search("update_skill"))
    assert "update_skill" in found and reason in found

    scoped = ScopedToolExecutor(composite, composite.all_tools)
    for name in ("get_platform_overview", "update_skill", "create_fleet", "set_roi_declaration", "inspect_my_traces"):
        for executor in (composite, scoped):
            result = await executor.execute_tool(ToolCall(id="c1", name=name, arguments={}))
            assert result.is_error
            assert reason in result.content, name
            assert "not enabled for" not in result.content


async def test_a_partner_task_is_told_which_platform_tools_are_withheld_and_why() -> None:
    with partner_task_scope():
        composite = _wired(USER)
        await _assert_told_why(composite, PLATFORM_TOOLS_WITHHELD_REASON)
        assert _capabilities(USER) == ["platform", "files"]
    # Wording only: what is wired is still the builder's reviewed read half.
    from app.api.v1.mcp_xtm import XTM_MCP_READ_TOOLS

    assert "get_skill" in composite.tool_names
    assert set(composite.tool_names) <= XTM_MCP_READ_TOOLS
    assert not set(composite.tool_names) & set(composite.withheld)


async def test_a_caller_with_no_account_is_told_its_own_reason() -> None:
    composite = _wired("anonymous")
    await _assert_told_why(composite, _NO_ACCOUNT_WITHHELD_REASON)
    assert PLATFORM_TOOLS_WITHHELD_REASON not in composite.withheld.values()
    assert _capabilities("anonymous") == ["platform", "files"]


def test_the_fleet_reads_a_named_partner_gets_are_not_withheld() -> None:
    with partner_task_scope(principal=PARTNER):
        composite = _wired(USER)
    assert "list_fleets" in composite.tool_names
    assert "list_fleets" not in composite.withheld
    assert composite.withheld["create_fleet"] == PLATFORM_TOOLS_WITHHELD_REASON


def test_a_group_the_agent_does_not_carry_is_never_withheld() -> None:
    composite = CompositeToolExecutor()
    with partner_task_scope():
        _add_platform_builder_tools(composite, None, USER, ["files"], agent_id=AGENT)  # type: ignore[arg-type]
    assert composite.withheld == {}


def test_a_signed_in_turn_is_unchanged() -> None:
    composite = _wired(USER)
    assert {"get_platform_overview", "update_skill", "create_fleet"} <= set(composite.tool_names)
    assert composite.withheld == {}
    assert _capabilities(USER) == GROUPS


@pytest.mark.parametrize("partner", [True, False])
def test_the_runners_and_traces_a_partner_never_gets_leave_the_capabilities_line(partner: bool) -> None:
    with partner_task_scope(partner):
        withheld = _builtin_groups_withheld("anonymous")
    assert ({"observability", "computer_use"} <= withheld) is partner
