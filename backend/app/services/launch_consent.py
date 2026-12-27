# SPDX-License-Identifier: Apache-2.0

"""What lets an agent start an attack simulation outside a CTEM case (#6849).

A tool declares that it starts, resumes or arranges a test on live systems
(``ToolDefinition.starts_test``). ``always_ask`` alone does not hold it: an agent that asks for no
approval, and a platform with approvals off, never show the card. So a launch runs only when

1. a person approved this very call, or
2. the fleet the turn acts for declares the validation gate and it is lifted at its level.

Elsewhere it pauses on the approval card where the turn can show one, and is refused where it cannot
(an assignment run of an agent that does not ask, a channel thread, an MCP client, a consult). A tool
that shipped before this rule (``StartsTest.unattended``) keeps running as any write, except in a fleet
whose validation gate waits: there it would go around the gate of the case.

This module names no provider: the tools are read from the turn's own definitions.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any

from app.tools.base import ToolCall, ToolDefinition, consent_screened

logger = logging.getLogger(__name__)

REFUSAL = (
    "Refused, nothing was started: {tool} starts an attack simulation on live systems, and nobody approved this "
    "call. Ask for it in a chat, where the person approves it on the card, or, for a CTEM case, file its "
    "validation gate (ctem:validation: followed by the case id) and re-test the case once it is approved."
)


class GateState(StrEnum):
    """The validation gate of the fleet a turn acts for."""

    #: No fleet, or one that declares no validation gate.
    NONE = "none"
    WAITS = "waits"
    LIFTED = "lifted"
    #: The fleet cannot be read: held as a gate that waits.
    UNREADABLE = "unreadable"


async def fleet_gate_state(db: Any, fleet_id: Any) -> GateState:
    """The state of *fleet_id*'s validation gate at its level, pins included."""
    from app.agents.builtin_fleet_docs import CTEM_VALIDATION_GATE
    from app.services.fleet_autonomy import fleet_autonomy_for_run, fleet_gate_keys, waiting_gate_keys

    if fleet_id is None:
        return GateState.NONE
    autonomy = await fleet_autonomy_for_run(db, fleet_id)
    if autonomy is None:
        return GateState.UNREADABLE
    if CTEM_VALIDATION_GATE not in fleet_gate_keys(autonomy[1]):
        return GateState.NONE
    return GateState.WAITS if CTEM_VALIDATION_GATE in waiting_gate_keys(*autonomy) else GateState.LIFTED


def needs_person(definition: ToolDefinition, state: GateState) -> bool:
    """Whether a launch of *definition* needs a person's approval in a turn whose fleet gate is *state* (pure)."""
    if definition.starts_test is None or state is GateState.LIFTED:
        return False
    if definition.starts_test.unattended:
        return state in (GateState.WAITS, GateState.UNREADABLE)
    return True


def install_launch_consent(
    composite: Any, state: GateState, *, can_ask: bool, approved_call_ids: set[str] | None = None
) -> None:
    """Hold the launches of *composite*'s tools to *state*: pause them where the turn can ask, else refuse them."""
    launches = {d.name: d for d in composite.all_tools if d.starts_test is not None}
    held = {name: d.starts_test for name, d in launches.items() if needs_person(d, state)}

    def _needs(call: ToolCall) -> bool:
        rule = held.get(call.name)
        return rule is not None and rule.launches(call.arguments)

    def _refusal(call: ToolCall) -> str | None:
        return REFUSAL.format(tool=call.name) if _needs(call) else None

    if not can_ask and held:
        composite.refuse_calls(held, _refusal)
    # Every other launch is screened too, so the tool itself reads that its turn was checked.
    screened = launches if can_ask else {name: d for name, d in launches.items() if name not in held}
    if screened:
        composite.require_consent(screened, _needs, approved_call_ids=approved_call_ids)


async def hold_launches(
    db: Any,
    composite: Any,
    fleet_of_turn: Callable[[], Awaitable[Any]],
    *,
    can_ask: bool,
    approved_call_ids: set[str] | None = None,
) -> None:
    """:func:`install_launch_consent` with the gate of the fleet *fleet_of_turn* answers.

    Reads nothing when no tool of the turn starts a test; a fleet that cannot be read holds its launches.
    """
    if not any(d.starts_test is not None for d in composite.all_tools):
        return
    try:
        state = await fleet_gate_state(db, await fleet_of_turn())
    except Exception:
        logger.warning("The turn's validation gate was not read: its launches wait", exc_info=True)
        state = GateState.UNREADABLE
    install_launch_consent(composite, state, can_ask=can_ask, approved_call_ids=approved_call_ids)


def launch_refusal(tool: str) -> str | None:
    """Why a launch tool must not act, read by the tool itself: its turn never checked the call.

    ``None`` when a person approved the call or the turn's check cleared it. A surface that installs no
    check (an MCP client, a flow step) is refused, never trusted.
    """
    return None if consent_screened() else REFUSAL.format(tool=tool)
