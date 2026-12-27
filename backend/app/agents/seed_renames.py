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

"""A seeded assignment that replaces one or several others keeps their row (#6825).

The seed deletes the built-in assignments it no longer lists, and their runs
with them (``assignment_runs.assignment_id`` cascades). An entry that names its
predecessors under :data:`RENAMED_FROM_KEY` is renamed in place instead:

- one predecessor row is kept and takes the new name, so its id, switch, run-as
  account, pause stamp, run history and poll cursor stay. It is the one an
  emergency stop holds, else one that is on, else one a platform pause (its
  fleet's, a quarantine) holds, else any;
- the runs of the other rows move to it and the rows are deleted, except a row a
  worker is running a run of: that run reads and writes its assignment until it
  ends, so the row stays, hears no event, and goes at a later boot;
- what the other rows had not read yet is not lost: the kept row polls from the
  oldest of their cursors and knows the events they already ran.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.agent import Agent
from app.models.assignment import Assignment, AssignmentRun
from app.services.assignment_pause import PERSON_PAUSE_REASONS, is_emergency_stopped

logger = logging.getLogger(__name__)

#: Seed key: the names this assignment had, or the assignments it replaces.
RENAMED_FROM_KEY = "renamed_from"

#: :func:`_switch_rank` of a row nobody has on.
_OFF = 3


def _switch_rank(row: Assignment) -> int:
    """Which predecessor's switch wins, lowest first."""
    if is_emergency_stopped(row):
        return 0
    if row.enabled:
        return 1
    if row.paused_reason and row.paused_reason not in {*PERSON_PAUSE_REASONS, "system_seed"}:
        return 2
    return _OFF


async def carry_over_renamed(db: AsyncSession, agent: Agent, data: dict[str, Any]) -> set[str]:
    """Rename the predecessors of the seed entry *data* into its row.

    Returns the names of the rows left for a later boot. Flushes; the seed
    commits.
    """
    old_names = list(data.get(RENAMED_FROM_KEY) or ())
    if not old_names:
        return set()
    rows = list(
        (
            await db.execute(
                select(Assignment)
                .where(
                    Assignment.agent_id == agent.id,
                    Assignment.name.in_([data["name"], *old_names]),
                    Assignment.operator_added.is_not(True),
                )
                .order_by(Assignment.created_at)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    old = [row for row in rows if row.name != data["name"]]
    if not old:
        return set()
    running = set(
        (
            await db.execute(
                select(AssignmentRun.assignment_id).where(
                    AssignmentRun.assignment_id.in_([row.id for row in old]),
                    AssignmentRun.status == "running",
                )
            )
        ).scalars()
    )

    kept = next((row for row in rows if row.name == data["name"]), None)
    if kept is None:
        kept = min(old, key=lambda row: (_switch_rank(row), row.id not in running, old_names.index(row.name)))
        old.remove(kept)
        logger.info("Built-in assignment '%s' (agent '%s') is now '%s'", kept.name, agent.slug, data["name"])
        await _rename_override(db, data["agent_slug"], kept.name, data["name"])
        kept.name = data["name"]
        heard = [row.id for row in old if _switch_rank(row) != _OFF]
        if heard and _switch_rank(kept) != _OFF:
            await _take_event_position(kept, heard)

    left: set[str] = set()
    replaced = aliased(Assignment)
    for row in old:
        await db.execute(
            update(AssignmentRun)
            .where(AssignmentRun.assignment_id == row.id, AssignmentRun.status != "running")
            .values(assignment_id=kept.id)
            .execution_options(synchronize_session=False)
        )
        moved = select(func.coalesce(replaced.execution_count, 0)).where(replaced.id == row.id).scalar_subquery()
        await db.execute(
            update(Assignment)
            .where(Assignment.id == kept.id)
            .values(execution_count=func.coalesce(Assignment.execution_count, 0) + moved)
            .execution_options(synchronize_session=False)
        )
        await db.refresh(kept, ["execution_count"])
        kept.last_triggered_at = max(filter(None, (kept.last_triggered_at, row.last_triggered_at)), default=None)
        # Read after the move, not from *running*: a run a worker started meanwhile
        # was not moved, and deleting its row would delete it.
        in_progress = await db.scalar(select(AssignmentRun.id).where(AssignmentRun.assignment_id == row.id).limit(1))
        if in_progress is not None:
            row.execution_count = 0
            row.trigger_type = "manual"
            left.add(row.name)
            logger.info("Built-in assignment '%s' stays until its run in progress ends", row.name)
        else:
            logger.info("Built-in assignment '%s' is replaced by '%s'", row.name, data["name"])
            await db.delete(row)
    await db.flush()
    return left


async def _rename_override(db: AsyncSession, agent_slug: str, old_name: str, new_name: str) -> None:
    """The operator's settings of the kept row follow its name (``services.builtin_overrides``)."""
    from app.services.builtin_overrides import load_override

    override = await load_override(db, agent_slug, old_name)
    if override is not None and await load_override(db, agent_slug, new_name) is None:
        override.assignment_name = new_name


async def _take_event_position(kept: Assignment, others: list[Any]) -> None:
    """The poll position of *others* joins the kept row's; a Redis failure never blocks the boot."""
    from app.core.redis import redis_client
    from app.services.event_poller import merge_event_positions

    try:
        await merge_event_positions(await redis_client(), kept.id, others)
    except Exception as exc:
        logger.warning(
            "Could not carry over the poll position of the assignments '%s' replaces: %r. An event that "
            "finished just before this boot may not start a run.",
            kept.name,
            exc,
        )
