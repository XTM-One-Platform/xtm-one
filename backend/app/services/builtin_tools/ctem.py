# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The ``ctem`` built-in group (#1748): the CTEM signal and case tools on any agent.

The built-in CTEM agents carry the signal tools (``ctem_signals.py``) and the
case tools (``ctem_cases.py``) by their slug. This group offers the same
functions to any agent it is bound to, plus ``triage_ctem_signals`` (dismiss,
restore or re-check signals, as ``POST /ctem-signals/triage``). Every call acts
for the person the turn or run acts for, with the rights of the CTEM pages
(``services/ctem/core/access.py``): an administrator or a ``decide`` right reads and
acts on the organization's signals and cases, a ``view`` right reads them and
every write is refused, anyone else reads and acts on the signals they recorded
and the cases their own read shows. An agent that already carries a function
keeps its own, so the group never offers the same function twice.

One CTEM group (#2443): the former ``ctem_read`` (#1337) and ``ctem_repair``
(#1778) groups are renamed into this one (``RENAMED_BUILTIN_GROUPS``). It serves
the enriched ``get_ctem_case`` read (who opened it, why each empty section is
empty), the administrator read ``list_ctem_attack_surface_passes`` and the
administrator functions of ``ctem_admin.py`` (purge, passes now, evaluate,
counts; #2830), and ``get_ctem_stage_assessment``, the acting person's stage
assessments with their history (#2936), the accepted-risk ledger (``ctem_accepted_risks.py``, #6744), and the exposure findings reads of
``ctem_findings.py`` (``list_exposure_findings``, ``get_exposure_finding``, #5188). The
inventory is read with the organization inventory functions (``search_assets``),
not here.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._shared import logger

CTEM_GROUP = "ctem"
#: The signals tile (#5222): every signal, signal source, pass and signal setting function.
SIGNALS_GROUP = "signals"
TRIAGE_TOOL = "triage_ctem_signals"
_SOURCE = f"builtin:{CTEM_GROUP}"


def _names() -> tuple[str, ...]:
    """Every function this module builds: the ``signals`` tile then the ``ctem`` tile (#5222)."""
    return (*signals_tool_names(), *cases_tool_names())


def signals_tool_names() -> tuple[str, ...]:
    """The functions of the ``signals`` tile (#5222): signals, sources, triage, passes and their settings."""
    from .ctem_admin import CTEM_ADMIN_TOOL_NAMES, TICKET_PRIORITIES_TOOL
    from .ctem_repair import PASSES_TOOL
    from .ctem_settings import SIGNALS_SETTINGS_TOOL, SIGNALS_SETTINGS_UPDATE_TOOL
    from .ctem_signals import CTEM_SIGNAL_TOOL_NAMES

    return (
        *CTEM_SIGNAL_TOOL_NAMES,
        TRIAGE_TOOL,
        PASSES_TOOL,
        *(name for name in CTEM_ADMIN_TOOL_NAMES if name != TICKET_PRIORITIES_TOOL),
        SIGNALS_SETTINGS_TOOL,
        SIGNALS_SETTINGS_UPDATE_TOOL,
    )


def cases_tool_names() -> tuple[str, ...]:
    """The functions of the ``ctem`` tile (#5222): cases, stage assessment, ticket priorities, case settings."""
    from .ctem_accepted_risks import RECORD_TOOL
    from .ctem_admin import TICKET_PRIORITIES_TOOL
    from .ctem_cases import CTEM_CASE_TOOL_NAMES
    from .ctem_settings import CASES_SETTINGS_TOOL, CASES_SETTINGS_UPDATE_TOOL, TICKET_BEHAVIORS_TOOL
    from .ctem_stage_assessment import STAGE_ASSESSMENT_TOOL

    return (
        *CTEM_CASE_TOOL_NAMES,
        RECORD_TOOL,
        STAGE_ASSESSMENT_TOOL,
        TICKET_PRIORITIES_TOOL,
        CASES_SETTINGS_TOOL,
        CASES_SETTINGS_UPDATE_TOOL,
        TICKET_BEHAVIORS_TOOL,
    )


def group_tool_names(group: str) -> tuple[str, ...]:
    """The functions *group* (``signals`` or ``ctem``) serves out of this module (#5222)."""
    if group == SIGNALS_GROUP:
        return signals_tool_names()
    if group == CTEM_GROUP:
        return cases_tool_names()
    raise ValueError(f"unknown CTEM tile {group!r}")


def offers_ctem_tools(builtin_tool_ids: Any, group: str = CTEM_GROUP) -> bool:
    """Whether a turn or run wires *group* (``ctem`` or ``signals``): bound to the agent, XTM One mode only."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return False
    return group in (builtin_tool_ids or ())


def _carried(agent: Any, builtin_tool_ids: Any) -> set[str]:
    """The functions the agent already holds by its slug."""
    from .ctem_cases import CTEM_CASE_TOOL_NAMES, offers_ctem_case_tools
    from .ctem_signals import CTEM_SIGNAL_TOOL_NAMES, offers_ctem_signal_tools

    slug, builtin = getattr(agent, "slug", None), bool(getattr(agent, "is_builtin", False))
    carried: set[str] = set()
    if offers_ctem_signal_tools(slug, is_builtin=builtin):
        carried.update(CTEM_SIGNAL_TOOL_NAMES)
    if offers_ctem_case_tools(slug, is_builtin=builtin):
        carried.update(CTEM_CASE_TOOL_NAMES)
    return carried


def ctem_tools_for(
    agent: Any, builtin_tool_ids: Any, *, user_id: str | None, group: str = CTEM_GROUP
) -> tuple[list[ToolDefinition], CallableToolExecutor] | None:
    """*group*'s tools (``ctem`` or ``signals``) for one turn or run, ``None`` when not wired or nothing is left to add."""
    if not user_id or not offers_ctem_tools(builtin_tool_ids, group):
        return None
    wanted = set(group_tool_names(group))
    carried = _carried(agent, builtin_tool_ids) & wanted
    if carried >= wanted:
        return None
    return build_ctem_group_tools(
        group, user_id=user_id, agent_id=str(getattr(agent, "id", "") or ""), leave_out=carried
    )


def build_ctem_group_tools(
    group: str, *, user_id: str, agent_id: str, leave_out: set[str] | frozenset[str] = frozenset()
) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The functions of *group* (``ctem`` or ``signals``), each stamped ``builtin:<group>`` (#5222)."""
    wanted = set(group_tool_names(group)) - set(leave_out)
    defs, executor = build_ctem_tools(user_id=user_id, agent_id=agent_id)
    for name in {d.name for d in defs} - wanted:
        executor.unregister(name)
    source = f"builtin:{group}"
    return [dataclasses.replace(d, source=source) for d in defs if d.name in wanted], executor


#: The CTEM reads the platform tools MCP server offers (#2911): no write, no administrator function.
CTEM_MCP_READ_TOOLS: tuple[str, ...] = ("list_ctem_cases", "get_ctem_case", "list_ctem_signals")


async def ctem_mcp_read_tools(db: Any, user: Any) -> tuple[list[ToolDefinition], CallableToolExecutor] | None:
    """The CTEM reads of ``/mcp/xtm`` for *user* (#2911), ``None`` when they get none.

    An agent of another instance reads a case or its signals through this
    server instead of asking a CTEM agent over A2A. Offered in XTM One mode to
    a caller with a CTEM right (administrator, ``view`` or ``decide``), the
    check of the CTEM pages; each call renders through the caller's own source
    read, as the case API does. Reads only: every other function of the group
    is left out of the definitions and the executor.
    """
    from app.core.config import settings
    from app.services.ctem.core import access as ctem_access

    if settings.is_copilot_like or await ctem_access.level(db, user) is None:
        return None
    defs, executor = build_ctem_tools(user_id=str(user.id), agent_id="")
    for name in {d.name for d in defs} - set(CTEM_MCP_READ_TOOLS):
        executor.unregister(name)
    return [d for d in defs if d.name in CTEM_MCP_READ_TOOLS], executor


#: The CTEM administrator tools ``/mcp/xtm`` offers an administrator (#3946): run a pass, read its outcomes.
CTEM_MCP_ADMIN_TOOLS: tuple[str, ...] = ("run_ctem_pass", "get_ctem_pass_outcomes")


def ctem_mcp_admin_tools(user_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor] | None:
    """The CTEM pass tools of ``/mcp/xtm`` acting for *user_id* in XTM One mode (#3946), else ``None``.

    An administrator's agent of another instance runs the attack-surface pass
    after configuring a provider, instead of asking a CTEM agent over A2A.
    The executor (``ctem_admin._admin``) re-reads the administrator check at
    each call and refuses anyone else; every other administrator function is
    left out.
    """
    from app.core.config import settings

    from .ctem_admin import build_ctem_admin_tools

    if settings.is_copilot_like:
        return None
    defs, executor = build_ctem_admin_tools(user_id=user_id)
    for name in {d.name for d in defs} - set(CTEM_MCP_ADMIN_TOOLS):
        executor.unregister(name)
    return [d for d in defs if d.name in CTEM_MCP_ADMIN_TOOLS], executor


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def build_ctem_tools(*, user_id: str, agent_id: str) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """Every function of the group, acting for *user_id*; case writes are recorded with *agent_id* as actor."""
    from .ctem_cases import build_ctem_case_tools
    from .ctem_signals import build_ctem_signal_tools

    signal_defs, signal_exec = build_ctem_signal_tools(user_id=user_id)
    case_defs, case_exec = build_ctem_case_tools(user_id=user_id, agent_id=agent_id)
    try:
        scope: uuid.UUID | None = uuid.UUID(str(user_id))
    except ValueError:
        scope = None

    async def _triage(
        action: str = "",
        ids: list[str] | None = None,
        state: str = "",
        trigger_path: str = "",
        dry_run: bool = False,
        limit: int = 0,
        cursor: str = "",
    ) -> str:
        """Dismiss, restore or re-check signals, as ``POST /ctem-signals/triage`` (#1505), for the acting person.

        One page per call (#2838): *limit* rows after *cursor*, decided within the call's deadline; the
        answer's ``next_cursor`` continues the selection and ``truncated`` says rows are left.
        """
        from app.core.database import async_session
        from app.services.ctem.core import access as ctem_access
        from app.services.ctem.scoping import scope_gate_store as scope_gate
        from app.services.organizations import get_primary

        if scope is None:
            return "No user: there are no signals to triage."
        if action not in scope_gate.TRIAGE_ACTIONS:
            return f"action must be one of: {', '.join(scope_gate.TRIAGE_ACTIONS)}."
        wanted: list[uuid.UUID] = []
        for raw in ids or []:
            try:
                wanted.append(uuid.UUID(str(raw)))
            except ValueError:
                return "ids must be the signal ids list_ctem_signals answers."
        if bool(wanted) == bool(state or trigger_path):
            return "Give either ids or a filter (state, trigger_path)."
        if len(wanted) > scope_gate.MAX_BULK:
            return f"At most {scope_gate.MAX_BULK} signals at once."
        if cursor:
            try:
                uuid.UUID(str(cursor))
            except ValueError:
                return "cursor must be the next_cursor a previous triage answered."
        try:
            async with async_session() as db:
                primary = await get_primary(db)
                if primary is None:
                    return "No organization is set up yet: there are no signals."
                reason = await ctem_access.refusal(db, scope, write=True)
                if reason is not None:
                    # Checked at call time for the person the turn or run acts for (#1748, #2441).
                    return f"Refused: {reason} Nothing was changed."
                from app.models.user import User

                user = await db.get(User, scope)
                if user is None:
                    return "No user: there are no signals to triage."
                # The reach of list_ctem_signals (reader_scope, agent reach): an administrator under
                # strict admin access for agent tools or the Platform Health reach triages their own.
                from .ctem_signals import reader_scope

                whole, _block = await reader_scope(db, scope, agent_reach=True)
                actor = (getattr(user, "name", None) or getattr(user, "email", None) or str(user.id))[:200]
                answer = await scope_gate.triage_page(
                    db,
                    organization_id=primary.id,
                    recorded_by=None if whole else str(user.id),
                    action=action,
                    actor=actor,
                    evaluator_id=user.id,
                    ids=wanted or None,
                    state=state or None,
                    trigger_path=trigger_path or None,
                    limit=limit or scope_gate.TRIAGE_PAGE,
                    cursor=cursor or None,
                    dry_run=dry_run,
                )
                if dry_run:
                    # Same selection and decisions, nothing written (#2341).
                    await db.rollback()
                else:
                    await db.commit()
                return _dump(answer)
        except Exception:
            logger.warning("CTEM signal triage failed", exc_info=True)
            return "Error: the signals could not be triaged right now. Say so; do not guess the outcome."

    executor = CallableToolExecutor()
    for name in (d.name for d in signal_defs):
        executor.register(name, signal_exec.handler(name))  # type: ignore[arg-type]
    executor.register(TRIAGE_TOOL, _triage)
    for name in (d.name for d in case_defs):
        executor.register(name, case_exec.handler(name))  # type: ignore[arg-type]

    # The enriched case read of the former read group, and the attack surface passes (#2443).
    from .ctem_read import build_case_read
    from .ctem_repair import PASSES_TOOL, build_ctem_repair_tools

    get_def, get_handler = build_case_read(user_id=user_id, agent_id=agent_id)
    executor.register(get_def.name, get_handler)
    case_defs = [get_def if d.name == get_def.name else d for d in case_defs]
    repair_defs, repair_exec = build_ctem_repair_tools(user_id=user_id)
    passes = next(d for d in repair_defs if d.name == PASSES_TOOL)
    executor.register(PASSES_TOOL, repair_exec.handler(PASSES_TOOL))  # type: ignore[arg-type]
    # The administrator functions that run the loop end to end (#2830): purge, passes, evaluate, counts.
    from .ctem_admin import build_ctem_admin_tools

    admin_defs, admin_exec = build_ctem_admin_tools(user_id=user_id)
    for name in (d.name for d in admin_defs):
        executor.register(name, admin_exec.handler(name))  # type: ignore[arg-type]
    # The stage assessments with their history, for a trend (#2936).
    from .ctem_stage_assessment import STAGE_ASSESSMENT_TOOL, build_ctem_stage_assessment_tools

    stage_defs, stage_exec = build_ctem_stage_assessment_tools(user_id=user_id)
    executor.register(STAGE_ASSESSMENT_TOOL, stage_exec.handler(STAGE_ASSESSMENT_TOOL))  # type: ignore[arg-type]
    # Recording an accepted risk of no case (#6744); the reads and the update of the ledger come with the case tools.
    from .ctem_accepted_risks import RECORD_TOOL, build_accepted_risk_tools

    risk_defs, risk_exec = build_accepted_risk_tools(user_id=user_id, agent_id=agent_id)
    executor.register(RECORD_TOOL, risk_exec.handler(RECORD_TOOL))  # type: ignore[arg-type]
    # The CTEM settings reads (#5188); the inventory summary and the findings reads are the
    # inventory tile's (#5222, builtin_tools/inventory_tile.py).
    from .ctem_settings import CTEM_SETTINGS_TOOL_NAMES, build_ctem_settings_tools

    settings_defs, settings_exec = build_ctem_settings_tools(user_id=user_id)
    settings_defs = [d for d in settings_defs if d.name in CTEM_SETTINGS_TOOL_NAMES]
    for name in (d.name for d in settings_defs):
        executor.register(name, settings_exec.handler(name))  # type: ignore[arg-type]

    from app.models.ctem_signal import SIGNAL_STATES, TRIGGER_PATHS
    from app.services.ctem.scoping.scope_gate_store import TRIAGE_ACTIONS

    triage = ToolDefinition(
        name=TRIAGE_TOOL,
        effects=Effects.ASKS,
        description=(
            "Dismiss, restore or re-check CTEM signals by ids or filter (case-opening ones skipped); "
            "dry_run previews. Paged by next_cursor."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(TRIAGE_ACTIONS)},
                "ids": {"type": "array", "items": {"type": "string"}},
                "state": {"type": "string", "enum": list(SIGNAL_STATES)},
                "trigger_path": {"type": "string", "enum": list(TRIGGER_PATHS)},
                "dry_run": {"type": "boolean"},
                "limit": {"type": "integer", "maximum": 2000},
                "cursor": {"type": "string"},
            },
            "required": ["action"],
        },
        source=_SOURCE,
    )
    definitions = [
        *(dataclasses.replace(d, source=_SOURCE) for d in signal_defs),
        triage,
        *(dataclasses.replace(d, source=_SOURCE) for d in case_defs),
        dataclasses.replace(passes, source=_SOURCE),
        *admin_defs,
        *stage_defs,
        *(d for d in risk_defs if d.name == RECORD_TOOL),
        *(dataclasses.replace(d, source=_SOURCE) for d in settings_defs),
    ]
    return definitions, executor


__all__ = [
    "CTEM_GROUP",
    "CTEM_MCP_READ_TOOLS",
    "SIGNALS_GROUP",
    "TRIAGE_TOOL",
    "build_ctem_group_tools",
    "build_ctem_tools",
    "cases_tool_names",
    "ctem_mcp_read_tools",
    "ctem_tools_for",
    "group_tool_names",
    "offers_ctem_tools",
    "signals_tool_names",
]
