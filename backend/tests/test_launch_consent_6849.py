# SPDX-License-Identifier: Apache-2.0

"""#6849: a tool that starts an attack simulation runs on a person's approval or a lifted gate, on every surface."""

from __future__ import annotations

from typing import Any

import pytest

from app.services import launch_consent as consent
from app.services.launch_consent import GateState
from app.tools.base import CallableToolExecutor, CompositeToolExecutor, StartsTest, ToolCall, ToolDefinition

NEW, OLD, SWITCH = "start_new_test", "start_old_test", "save_test"


def _composite(ran: list[str]) -> CompositeToolExecutor:
    executor, definitions = CallableToolExecutor(), []
    for name, rule in ((NEW, StartsTest()), (OLD, StartsTest(unattended=True)), (SWITCH, StartsTest(when="run_now"))):

        async def _act(_name: str = name, **_kw: Any) -> str:
            if _name == NEW and (refused := consent.launch_refusal(_name)):
                return refused
            ran.append(_name)
            return "started"

        executor.register(name, _act)
        schema = {"type": "object", "properties": {"run_now": {"type": "boolean"}}}
        definitions.append(ToolDefinition(name, name, schema, source="integration:x", starts_test=rule))
    composite = CompositeToolExecutor()
    composite.add_tools(definitions, executor)
    return composite


async def _call(composite: CompositeToolExecutor, name: str, **arguments: Any) -> str:
    call = ToolCall(id=f"c-{name}", name=name, arguments=arguments)
    await composite.prepare_consent([call])
    return str((await composite.execute_tool(call)).content)


@pytest.mark.parametrize(
    ("state", "ran_alone"),
    [
        (GateState.NONE, [OLD]),
        (GateState.WAITS, []),
        (GateState.UNREADABLE, []),
        (GateState.LIFTED, [NEW, OLD]),
    ],
)
async def test_a_turn_that_can_ask_nobody_starts_only_what_its_gate_allows(
    state: GateState, ran_alone: list[str]
) -> None:
    ran: list[str] = []
    composite = _composite(ran)
    consent.install_launch_consent(composite, state, can_ask=False)
    for name in (NEW, OLD):
        await _call(composite, name)
    assert ran == ran_alone


async def test_a_call_that_launches_nothing_is_not_held() -> None:
    ran: list[str] = []
    composite = _composite(ran)
    consent.install_launch_consent(composite, GateState.WAITS, can_ask=False)
    await _call(composite, SWITCH)
    assert "nothing was started" in await _call(composite, SWITCH, run_now=True)
    assert ran == [SWITCH]


async def test_a_surface_that_checks_nothing_starts_nothing() -> None:
    ran: list[str] = []
    assert "nothing was started" in await _call(_composite(ran), NEW)
    assert ran == []


async def test_the_approval_covers_the_approved_call_alone() -> None:
    ran: list[str] = []
    composite = _composite(ran)
    consent.install_launch_consent(composite, GateState.NONE, can_ask=True, approved_call_ids={f"c-{NEW}"})
    await _call(composite, NEW)
    assert ran == [NEW]


async def test_a_fleet_that_cannot_be_read_holds_every_launch() -> None:
    async def _fleet() -> Any:
        raise RuntimeError("no database")

    ran: list[str] = []
    composite = _composite(ran)
    await consent.hold_launches(None, composite, _fleet, can_ask=False)
    for name in (NEW, OLD):
        await _call(composite, name)
    assert ran == []


@pytest.mark.parametrize(
    ("rule", "arguments", "launches"),
    [
        (StartsTest(), {}, True),
        (StartsTest(when="run_now"), {}, False),
        (StartsTest(when="run_now", by_default=True), {}, True),
        (StartsTest(when="run_now", by_default=True), {"run_now": False}, False),
        (StartsTest(when="run_now"), "not an object", True),
    ],
)
def test_what_makes_a_call_a_launch(rule: StartsTest, arguments: Any, launches: bool) -> None:
    assert rule.launches(arguments) is launches
