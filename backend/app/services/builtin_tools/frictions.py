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

"""Coordination tools of the friction ledger: record, list and dispose of a run's frictions.

``record_friction`` is the agent's own observation (kind ``manual``);
``list_frictions`` reads what the platform and the agent recorded;
``dispose_friction`` classifies one and names what carries its fix. The
store and the automatic records live in ``services/frictions.py``.

No approval of any kind: these tools write only the caller's own ledger rows,
those of the agents its trace supervision grant names (#1928), and those of
the home members of a fleet it orchestrates (#3881).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from app.core.utils import format_exception_message
from app.models.agent_friction import FRICTION_CLASSES, FRICTION_DISPOSITIONS, FRICTION_KINDS
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

if TYPE_CHECKING:
    from sqlalchemy import Select

logger = logging.getLogger(__name__)

_CLASSES = [c for c in FRICTION_CLASSES if c != "unclassified"]


def _line(f: dict, *, with_run: bool = False) -> str:
    head = f"- `{f['id']}` {f['kind']}"
    if with_run and f.get("run_id"):
        # Listed across runs: the run a friction belongs to, for get_run or a trace read.
        head += f" in run {f['run_id']}"
    if f.get("tool"):
        head += f" on {f['tool']}"
    if (f.get("count") or 1) > 1:
        head += f" (x{f['count']})"
    disposition = f.get("disposition")
    head += (
        f", {f['class']} -> {disposition['kind']}" + (f" {disposition['ref']}" if disposition.get("ref") else "")
        if disposition
        else ", undisposed"
    )
    evidence = (f.get("evidence") or "").replace("\n", " ")
    if len(evidence) > 200:
        evidence = evidence[:199] + "…"
    return f"{head}\n  {evidence}" if evidence else head


async def _supervised_agents(
    user_id: str, own_agent_id: str, allowlist: Sequence[object], allow_cross_agent: bool
) -> list[uuid.UUID] | None:
    """The other agents whose frictions this caller may list and dispose of: the
    trace supervision grant (``traces._supervision_scope``), nothing new.
    ``None`` is every agent (an admin carrying ``inspect_agent_traces``);
    ``[]`` none (Platform Health and sandbox copies included) (#1928)."""
    from app.core.utils import safe_uuid
    from app.services.builtin_tools.traces import _health_refuses_other_agents

    if _health_refuses_other_agents():
        return []
    if allow_cross_agent and safe_uuid(user_id or "") is not None:
        from sqlalchemy import select

        from app.api.v1.helpers import agent_tool_admin_bypass
        from app.core.database import async_session
        from app.models.user import User

        async with async_session() as db:
            user = (await db.execute(select(User).where(User.id == safe_uuid(user_id)))).scalar_one_or_none()
        if agent_tool_admin_bypass(user):
            return None
    own = safe_uuid(own_agent_id or "")
    agents = {u for u in (safe_uuid(str(a)) for a in allowlist or []) if u is not None and u != own}
    return sorted(agents, key=str)


def _orchestrated_members_query(own: uuid.UUID) -> Select[tuple[uuid.UUID | None]]:
    """The home members of the live fleets *own* orchestrates."""
    from sqlalchemy import select

    from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember

    return (
        select(FleetMember.agent_id)
        .join(Fleet, Fleet.id == FleetMember.fleet_id)
        .where(
            Fleet.orchestrator_agent_id == own,
            Fleet.is_archived.is_(False),
            FleetMember.role == FLEET_ROLE_MEMBER,
            FleetMember.agent_id.isnot(None),
        )
    )


async def _orchestrated_members(own_agent_id: str) -> list[uuid.UUID]:
    """The home members of the fleets *own_agent_id* orchestrates: the audience a
    ``scope: fleet`` friction event routes to the orchestrator, so it may list
    and dispose of what it is woken for (#3881). Connected agents and other
    fleets stay out; a failed read reaches no one."""
    from app.core.utils import safe_uuid

    own = safe_uuid(own_agent_id or "")
    if own is None:
        return []
    from app.core.database import async_session

    try:
        async with async_session() as db:
            rows = (await db.execute(_orchestrated_members_query(own))).scalars().all()
    except Exception as exc:
        logger.warning("fleet reach of %s not read: %s", own, format_exception_message(exc))
        return []
    return sorted({r for r in rows if isinstance(r, uuid.UUID) and r != own}, key=str)


def build_friction_tools(
    user_id: str,
    agent_id: str,
    *,
    run_id: str | uuid.UUID | None = None,
    supervision_target_agent_ids: Sequence[object] | None = None,
    allow_cross_agent: bool = False,
) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The three ledger tools for *agent_id* acting for *user_id*.

    A friction recorded with ``record_friction`` goes under the run's bound
    scope when there is one (the run, its assignment and work item), else
    under *run_id* (a chat turn of a run), else under the agent alone.
    ``list_frictions`` and ``dispose_friction`` also reach the frictions of the
    agents the trace supervision grant names (*supervision_target_agent_ids*,
    every agent for an admin when *allow_cross_agent*, the agent carrying
    ``inspect_agent_traces``), so a supervisor closes what it is notified of,
    and the home members of a fleet the agent orchestrates (#3881).
    """
    allowlist = list(supervision_target_agent_ids or [])

    async def _reach() -> list[uuid.UUID] | None:
        members = await _orchestrated_members(agent_id)
        if not allowlist and not members and not allow_cross_agent:
            return []
        return await _supervised_agents(user_id, agent_id, [*allowlist, *members], allow_cross_agent)

    def _scope():
        from app.services.frictions import current_friction_scope, make_scope

        return current_friction_scope() or make_scope(agent_id, user_id=user_id or None, run_id=run_id)

    async def _record_friction(what: str, where: str = "", evidence: str = "") -> str:
        from app.services.frictions import record_friction

        what = (what or "").strip()
        if not what:
            return "Error: what is required: one line saying what the run struggled with."
        scope = _scope()
        if scope is None:
            return "Error: no agent to record the friction for."
        text = what if not evidence.strip() else f"{what}\n{evidence.strip()}"
        try:
            friction, created = await record_friction(scope, kind="manual", tool=(where or "").strip(), evidence=text)
        except Exception as exc:
            logger.error("record_friction failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: the friction was not recorded. Please try again."
        verb = "Recorded" if created else f"Already recorded in this run, now x{friction['count']}"
        return (
            f"{verb}: friction `{friction['id']}` (manual{', ' + friction['tool'] if friction['tool'] else ''}). "
            "Dispose of it with dispose_friction once its fix is filed."
        )

    async def _list_frictions(
        run_id: str = "",
        agent_id: str = "",
        undisposed: bool = False,
        since_hours: int = 0,
        limit: int = 50,
        offset: int = 0,
        kind: str = "",
    ) -> str:
        from app.services.frictions import list_frictions

        kinds = [k.strip() for k in (kind or "").split(",") if k.strip()]
        unknown = [k for k in kinds if k not in FRICTION_KINDS]
        if unknown:
            return f"Error: unknown kind {', '.join(unknown)}; kinds: {', '.join(FRICTION_KINDS)}. Nothing was listed."

        scope = _scope()
        target_run = (run_id or "").strip() or None
        target_agent = (agent_id or "").strip() or None
        if target_run is None and target_agent is None:
            # Default: this run's frictions, else this agent's.
            if scope is not None and scope.run_id is not None:
                target_run = str(scope.run_id)
            elif scope is not None:
                target_agent = str(scope.agent_id)
        since = datetime.now(UTC) - timedelta(hours=int(since_hours)) if since_hours and since_hours > 0 else None
        try:
            supervised = await _reach()
            rows, total = await list_frictions(
                user_id=user_id or None,
                agent_id=target_agent,
                run_id=target_run,
                undisposed=undisposed,
                since=since,
                limit=limit,
                offset=offset,
                kinds=kinds or None,
                supervised_agent_ids=supervised,
            )
        except ValueError as exc:
            # An id prefix starting several or none, or a value that is no id.
            return f"Error: {exc}. Nothing was listed."
        except Exception as exc:
            logger.error("list_frictions failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: failed to list the frictions. Please try again."
        what = f"run {target_run}" if target_run else f"agent {target_agent}"
        if kinds:
            what += f" of kind {', '.join(kinds)}"
        if not rows:
            unfiltered = not undisposed and not kinds and since is None and not offset
            if target_run is not None and await _hidden_run(target_run, supervised, unfiltered=unfiltered):
                # Frictions exist but outside this caller's reach: never answer "none" (#1928).
                return (
                    f"The frictions of {what} are not visible to you: it is another agent's run, outside "
                    "your supervision grant (the agents inspect_agent_traces may read). That agent's own "
                    "run or a supervisor of it lists and disposes of them."
                )
            return f"No {'undisposed ' if undisposed else ''}friction recorded for {what}."
        shown_to = int(offset or 0) + len(rows)
        lines = [f"{total} friction(s) for {what}{' (undisposed)' if undisposed else ''}, showing {len(rows)}:"]
        lines.extend(_line(r, with_run=target_run is None) for r in rows)
        if shown_to < total:
            lines.append(f"More: call again with offset={shown_to}.")
        return "\n".join(lines)

    async def _dispose_friction(id: str, friction_class: str, disposition: str, ref: str = "") -> str:
        from app.services.frictions import FrictionNotFoundError, dispose_friction

        try:
            friction = await dispose_friction(
                id,
                agent_id=agent_id,
                user_id=user_id or None,
                friction_class=(friction_class or "").strip(),
                disposition=(disposition or "").strip(),
                ref=ref,
                supervised_agent_ids=await _reach(),
            )
        except FrictionNotFoundError:
            return f"Error: no friction `{id}` of yours: list them with list_frictions."
        except ValueError as exc:
            return f"Error: {exc}. Nothing was changed."
        except Exception as exc:
            logger.error("dispose_friction failed: %s", format_exception_message(exc), exc_info=True)
            return "Error: the friction was not disposed of. Please try again."
        answer = f"Disposed of friction `{friction['id']}`:\n{_line(friction)}"
        if friction.get("warning"):
            answer += f"\nWarning: {friction['warning']}."
        return answer

    async def _hidden_run(target_run: str, supervised: list[uuid.UUID] | None, *, unfiltered: bool) -> bool:
        """Whether *target_run* holds frictions none of which this caller may read.
        A filtered listing first checks the run's visible frictions, so a filter
        never turns a refusal into "none" (#3881)."""
        from app.services.frictions import count_run_frictions, list_frictions

        try:
            if not unfiltered:
                _, seen = await list_frictions(
                    user_id=user_id or None, run_id=target_run, limit=1, supervised_agent_ids=supervised
                )
                if seen:
                    return False
            return await count_run_frictions(target_run) > 0
        except Exception:
            return False

    executor = CallableToolExecutor()
    executor.register("record_friction", _record_friction)
    executor.register("list_frictions", _list_frictions)
    executor.register("dispose_friction", _dispose_friction)

    definitions = [
        ToolDefinition(
            name="record_friction",
            effects=Effects.ASKS,
            description=(
                "Record a friction of this run: what a better tool, skill, prompt or document would "
                "have spared (a tool missing or wrong, a rule applied from memory, a step a person "
                "pointed out, a large read for one fact). Tool errors are recorded by the platform. "
                "Repeats in a run are counted. Then file its fix and call dispose_friction. A call "
                "meant to fail takes expect_error (true or a reason): its error is recorded disposed."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "what": {"type": "string", "description": "One line: what the run struggled with"},
                    "where": {"type": "string", "description": "Tool, skill section, prompt or object (optional)"},
                    "evidence": {"type": "string", "description": "Error, call or observation (max 2,000 chars)"},
                },
                "required": ["what"],
            },
            source="builtin:coordination",
        ),
        ToolDefinition(
            name="list_frictions",
            effects=Effects.READ,
            description=(
                "List frictions, newest first (default: this run's), with count, class and "
                "disposition. "
                f"Kinds: {', '.join(FRICTION_KINDS)}."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "run_id": {"type": "string", "description": "A run's id or prefix (default: this run)"},
                    "agent_id": {"type": "string", "description": "An agent's id or prefix, across runs"},
                    "kind": {"type": "string", "description": "Kinds, comma-separated"},
                    "undisposed": {"type": "boolean", "description": "No disposition yet"},
                    "since_hours": {"type": "integer", "description": "Seen in the last N hours"},
                    "limit": {"type": "integer", "description": "Page size (default 50, max 100)"},
                    "offset": {"type": "integer", "description": "Frictions to skip (the next offset named)"},
                },
            },
            source="builtin:coordination",
        ),
        ToolDefinition(
            name="dispose_friction",
            effects=Effects.ASKS,
            description=(
                "Classify a friction and name its fix: class harness (tool or platform fix; any HTTP 5xx), "
                "procedure (skill), persona_prompt_trigger, knowledge, or platform_acceptable (a rollout resume, "
                "the call's own wrong argument); disposition work_item (ref: item id or 8+ char prefix), "
                "shared_state (ref: key), skill_edit or prompt_edit (ref: object and section), or accepted."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "The friction's id or prefix, from list_frictions or record_friction",
                    },
                    "friction_class": {"type": "string", "enum": _CLASSES},
                    "disposition": {"type": "string", "enum": list(FRICTION_DISPOSITIONS)},
                    "ref": {"type": "string", "description": "What carries the fix (required unless accepted)"},
                },
                "required": ["id", "friction_class", "disposition"],
            },
            source="builtin:coordination",
        ),
    ]
    return definitions, executor
