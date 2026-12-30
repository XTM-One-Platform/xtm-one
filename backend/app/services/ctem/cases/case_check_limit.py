# SPDX-License-Identifier: Apache-2.0

"""What the run of a case check may call, its delegated tasks included (#7377).

A check reads. It records what it read on its own case, closes it when the existing evidence rules are met,
files a decision card, or asks the loop to go on. It starts no simulation, writes no ticket, message or
production change, arms no timer and leaves every decision already waiting as it is: the normal loop does that
afterwards, under its usual approvals.

Allowed by what a tool declares it does, never by a list of the tools refused: a tool added tomorrow that writes
is refused until it is named here.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from app.services.tool_classification import definition_tool_type, effects_of
from app.tools.base import ToolCall, ToolDefinition, call_is_read_only

#: What ``update_ctem_case`` may carry: what was read, the close, the hand-over to the loop.
_CASE_ARGUMENTS = frozenset(
    {
        "case_id",
        "note",
        "check_result",
        "side_findings",
        "request_loop",
        "reason",
        "evidence",
        "state",
        "expected_state",
        "resolution_kind",
    }
)

#: The results of a validation that close a case.
_CLOSING_RESULTS = frozenset({"passed", "not_exposed"})

#: What a decision card of a check may carry. No ``payload_json`` (it can send a message) and no ``fleet_impact``.
_CARD_ARGUMENTS = frozenset(
    {
        "title",
        "description",
        "owner_agent_id",
        "priority",
        "correlation_key",
        "due_at",
        "status",
        "needs_human",
        "ask",
        "recipient",
        "blocked_reason",
        "dedupe",
        "dedupe_by",
    }
)

_HAND_OVER = (
    "When the case needs it, record the check and ask the loop to go on with update_ctem_case request_loop=true "
    "and a reason: it does it under its usual approvals."
)


def _refused(why: str) -> str:
    return f"Refused, nothing was run: this run is a check of one case, {why}. {_HAND_OVER}"


async def refusal(case_id: str, definition: ToolDefinition | None, call: ToolCall) -> str | None:
    """Why the check of *case_id* may not make *call*, ``None`` when it may."""
    if definition is None:
        return _refused(f"and {call.name} does not say what it does")
    arguments: Mapping[str, Any] = call.arguments if isinstance(call.arguments, dict) else {}
    if definition.starts_test is not None and definition.starts_test.launches(dict(arguments)):
        return _refused(f"which starts no simulation ({call.name})")
    if not definition.writes and (
        definition_tool_type(definition) == "read"
        or effects_of(definition).only_looks
        or call_is_read_only(definition, arguments)
    ):
        return None
    rule = _WRITES.get(call.name) if definition.source.startswith("builtin") else None
    if rule is None:
        return _refused(f"which reads and records what it read, and {call.name} changes something else")
    return await rule(case_id, arguments)


async def _allowed(_case_id: str, _arguments: Mapping[str, Any]) -> str | None:
    return None


def _given(arguments: Mapping[str, Any]) -> set[str]:
    return {name for name, value in arguments.items() if value not in (None, "", False, [], {})}


def _other_case(case_id: str, arguments: Mapping[str, Any]) -> str | None:
    named = str(arguments.get("case_id") or "").strip().lower()
    if case_id and named == case_id.lower():
        return None
    return _refused(f"and writes on that case only: case_id must be {case_id or 'the case it checks (none)'}")


async def _case_update(case_id: str, arguments: Mapping[str, Any]) -> str | None:
    if other := _other_case(case_id, arguments):
        return other
    if extra := sorted(_given(arguments) - _CASE_ARGUMENTS):
        return _refused(f"which does not write {', '.join(extra)}")
    state = str(arguments.get("state") or "").strip()
    if not state:
        return None
    if state != "resolved" or str(arguments.get("resolution_kind") or "").strip() in ("dismissed", "not_relevant"):
        return _refused("which only closes a case its evidence proves fixed (state resolved)")
    return await _unproven_close(case_id)


async def _validation(case_id: str, arguments: Mapping[str, Any]) -> str | None:
    if other := _other_case(case_id, arguments):
        return other
    if str(arguments.get("result") or "").strip() in _CLOSING_RESULTS:
        return await _unproven_close(case_id)
    return None


async def _unproven_close(case_id: str) -> str | None:
    """A close rests on the open devices of the case, read by this check: a control read alone proves nothing."""
    from app.core.database import async_session
    from app.services.ctem.cases import case_check
    from app.services.ctem.scoping import case_history

    wanted = uuid.UUID(case_id)
    async with async_session() as db:
        history = (await case_history.events_of(db, [wanted])).get(wanted, [])
    if case_check.proves_recovery(history):
        return None
    return (
        "Refused, nothing was changed: a check closes a case only after it read each of its open devices at the "
        "source and found none open. Record that read first with update_ctem_case check_result (status read, one "
        "entry per open device); a control read alone does not prove recovery."
    )


async def _waiting_keys(case_id: str) -> set[str]:
    from app.core.database import async_session
    from app.services.ctem.cases import open_gates

    async with async_session() as db:
        return await open_gates.open_gate_item_keys(db, case_id)


async def _remediation(case_id: str, arguments: Mapping[str, Any]) -> str | None:
    if other := _other_case(case_id, arguments):
        return other
    if f"ctem:remediation:{case_id}" in await _waiting_keys(case_id):
        return _refused("and the remediation decision already waiting stays as it is")
    return None


async def _card(case_id: str, arguments: Mapping[str, Any]) -> str | None:
    """A new decision card about the case; every other work item starts somebody's work."""
    key = str(arguments.get("correlation_key") or "").strip()
    about_case = bool(case_id) and key.startswith("ctem:") and key.endswith(case_id)
    if arguments.get("needs_human") is not True or not about_case:
        return _refused(
            "which files only a decision card about its case: needs_human true, an ask, and a correlation_key "
            f"starting with ctem: and ending with {case_id or 'the case id'}"
        )
    if extra := sorted(_given(arguments) - _CARD_ARGUMENTS):
        return _refused(f"and its decision card carries no {', '.join(extra)}")
    ask = arguments.get("ask")
    if isinstance(ask, str):
        try:
            ask = json.loads(ask)
        except ValueError:
            ask = None
    if not isinstance(ask, dict):
        return _refused("and its decision card needs an ask")
    if key in await _waiting_keys(case_id):
        return _refused("and the decision already waiting under this key stays as it is")
    return None


#: The writes a check may make: on its case, its cards, and the run's own background tasks (which carry the limit).
_WRITES: dict[str, Callable[[str, Mapping[str, Any]], Awaitable[str | None]]] = {
    "update_ctem_case": _case_update,
    "record_ctem_case_validation": _validation,
    "decide_ctem_case_remediation": _remediation,
    "create_work_item": _card,
    **dict.fromkeys(
        (
            "spawn_background_task",
            "cancel_background_task",
            "collect_task_results",
            "clear_collected",
            "wait",
            "load_tools",
            "load_skill",
            "read_skill_resource",
            "record_friction",
            "dispose_friction",
        ),
        _allowed,
    ),
}
