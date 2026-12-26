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

"""Stamp the traces and rollups written earlier with their attribution and department.

The trace sink stamps every new trace (``attribution.stamp_traces``). The
traces written before, and their ``llm_daily_stats`` rows, are stamped once
by this walk, run from the trace maintenance in bounded steps (the days a
time budget allows per run), newest first, from today back to the oldest day
with data. Where it stands is the ``trace_attribution_backfill`` row, so a
restart resumes it.

Per day:

* the traces with no attribution, and - once a department exists - those
  whose department was never resolved (or resolved before an administrator's
  "apply the mapping to history"), get :func:`stamp_traces`'s stamp, their
  department marked ``department_backfilled``; the day's rollup is recorded
  stale, so ``rebuild_daily_stats`` rebuilds it from them;
* the day's rollup rows with no attribution get the rule the rollup can
  answer alone - its user, else its agent's owner (it carries no run nor
  parent) - and their department, at once: a day whose traces the purge
  removed has nothing better, and a day with traces reads stamped until its
  rebuild replaces them with the trace-level stamp. Rows the stamp puts on the
  same key are folded into one (:func:`_write_rollup_stamps`).

Every stamp is a condition on what is still missing, so a second walk changes
nothing (idempotent), and the cursor is saved after each day, so a failure
keeps the days before it. The walk starts again when the first department is
created (the history is then resolved from that first mapping) and when an
administrator asks to apply the mapping to history (``restart_walk`` with
*rewrite*), from a first day on when they name one (#6349: after a cost
department is set on an agent or a fleet, re-attribute the window since);
otherwise a mapping change never rewrites history. A rewrite resolves the
department of a stamped trace again by ``attribution.place_departments`` - the
carrier or the owner of its agent at the time of the trace, never those of
today (#6650, #6669); its attribution stands -, the rollup of a day with traces by its rebuild, and a
purged day's rollup rows by the rule a rollup row can answer alone
(:func:`_rollup_departments`). The last
:data:`_RECHECK_DAYS` days are walked on every run: a replica still on the
previous build writes unstamped traces during a rolling deploy.

Writes run under the rollup lock (``trace_storage.DAILY_STATS_LOCK_SQL``),
taken before any trace row is locked, like the repricing.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, null, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.department import TraceAttributionBackfill
from app.models.llm_trace import LLM_TRACE_SOURCES, LLMDailyStats, LLMTrace
from app.services import agent_carriers
from app.services.agent_ownership import accountable_owners
from app.services.departments import DepartmentMap, load_department_map, resolve_user_departments
from app.services.tracing.attribution import (
    BASIS_CARRIER,
    BASIS_OWNER,
    BASIS_PERSON,
    TraceRefs,
    cost_departments,
    place_departments,
    stamp_traces,
)
from app.services.tracing.latency_histogram import (
    encode_histogram,
    merge_histograms,
    normalize_histogram,
    percentile_from_histogram,
)

logger = logging.getLogger(__name__)

_STATE_ID = 1
#: The most days of history one run walks, and how long it keeps walking.
_DAYS_PER_RUN = 60
_BUDGET_SECONDS = 20.0
_RECHECK_DAYS = 2
_BATCH = 1000

_STAMP_TRACE_SQL = text(
    """
    UPDATE llm_traces SET
        attributed_user_id = :attributed_user_id,
        attribution = :attribution,
        department_id = :department_id,
        department_resolved_at = :department_resolved_at,
        department_backfilled = :department_backfilled,
        department_basis = :department_basis,
        agent_name_snapshot = COALESCE(agent_name_snapshot, :agent_name_snapshot)
    WHERE id = :trace_id
    """
)

_STAMP_ROLLUP_SQL = text(
    """
    UPDATE llm_daily_stats SET
        attributed_user_id = :attributed_user_id,
        attribution = :attribution,
        department_id = :department_id,
        department_basis = :department_basis,
        department_backfilled = :department_backfilled,
        agent_name_snapshot = :agent_name_snapshot
    WHERE id = :row_id
    """
)


@dataclass
class BackfillResult:
    days: int = 0
    traces: int = 0
    rollup_rows: int = 0
    completed: bool = False


async def _state(db: AsyncSession, *, lock: bool = False) -> TraceAttributionBackfill:
    """The walk's row, created when missing; *lock* reads it as committed and holds it until the commit."""
    state = await db.get(
        TraceAttributionBackfill, _STATE_ID, populate_existing=lock, with_for_update=True if lock else None
    )
    if state is None:
        state = TraceAttributionBackfill(id=_STATE_ID)
        db.add(state)
        await db.flush()
    return state


async def restart_walk(db: AsyncSession, *, rewrite: bool = False, since: date | None = None) -> None:
    """Walk the history again, in the caller's transaction; *rewrite* resolves every department again.

    *since* bounds a rewrite to the days from that one on (the walk stops
    there); None rewrites every day. A walk that never reached the oldest day
    is never bounded: the older days still wait for their first stamp. A
    bounded rewrite still running had reached it, so another one asked
    meanwhile stays bounded, to the earlier of the two days: one carrier set
    after another never rewrites the days before them (#6669).
    """
    state = await _state(db, lock=True)
    if state.completed_at is None:
        running = state.department_rewrite_from if state.department_rewrite_before is not None else None
        since = min(since, running) if since is not None and running is not None else None
    state.cursor_date = None
    state.completed_at = None
    if rewrite:
        state.department_rewrite_before = datetime.now(UTC)
        state.department_rewrite_from = since


async def backfill_state(db: AsyncSession) -> dict[str, Any]:
    """Where the walk stands: the Departments screen and ``reattribute_llm_usage`` read it."""
    state = await db.get(TraceAttributionBackfill, _STATE_ID)
    if state is None:
        return {"started": False, "completed_at": None, "cursor_date": None, "rewrite_requested_at": None}
    return {
        "started": True,
        "completed_at": state.completed_at.isoformat() if state.completed_at else None,
        "cursor_date": state.cursor_date.isoformat() if state.cursor_date else None,
        "rewrite_requested_at": (
            state.department_rewrite_before.isoformat() if state.department_rewrite_before else None
        ),
        "rewrite_since": (
            state.department_rewrite_from.isoformat()
            if state.department_rewrite_before and state.department_rewrite_from
            else None
        ),
    }


def _day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    return start, start + timedelta(days=1)


async def _oldest_day(db: AsyncSession) -> date | None:
    """The oldest UTC day with a trace or a rollup row."""
    from app.services.tracing.read_store import oldest_trace_started_at

    oldest_trace = await oldest_trace_started_at(db)
    oldest_rollup = (await db.execute(select(func.min(LLMDailyStats.date)))).scalar()
    days = [value for value in (oldest_rollup, oldest_trace.astimezone(UTC).date() if oldest_trace else None) if value]
    return min(days) if days else None


def _trace_needs(mapping: DepartmentMap, rewrite_before: datetime | None):
    needs = [LLMTrace.attribution.is_(None)]
    if mapping.configured:
        needs.append(LLMTrace.department_resolved_at.is_(None))
        if rewrite_before is not None:
            needs.append(LLMTrace.department_resolved_at < rewrite_before)
    return or_(*needs)


def _parent_id(row: Any) -> uuid.UUID | None:
    if row.parent_trace_id is not None:
        return row.parent_trace_id
    try:
        return uuid.UUID(str(row.metadata_parent)) if row.metadata_parent else None
    except ValueError:
        return None


async def _stamp_day_traces(
    db: AsyncSession, day: date, mapping: DepartmentMap, rewrite_before: datetime | None
) -> int:
    from app.services.trace_storage import DAILY_STATS_LOCK_SQL, mark_daily_stats_stale

    start, end = _day_bounds(day)
    stamped = 0
    last_id: uuid.UUID | None = None
    while True:
        query = (
            select(
                LLMTrace.id,
                LLMTrace.user_id,
                LLMTrace.agent_id,
                LLMTrace.assignment_run_id,
                LLMTrace.parent_trace_id,
                LLMTrace.metadata_json["parent_trace_id"].astext.label("metadata_parent"),
                LLMTrace.conversation_id,
                LLMTrace.attribution,
                LLMTrace.attributed_user_id,
                LLMTrace.started_at,
            )
            .where(
                LLMTrace.source.in_(LLM_TRACE_SOURCES),
                LLMTrace.started_at >= start,
                LLMTrace.started_at < end,
                _trace_needs(mapping, rewrite_before),
            )
            .order_by(LLMTrace.id)
            .limit(_BATCH)
        )
        if last_id is not None:
            query = query.where(LLMTrace.id > last_id)
        rows = (await db.execute(query)).all()
        if not rows:
            break
        last_id = rows[-1].id
        unstamped = {
            row.id: TraceRefs(
                row.user_id,
                row.agent_id,
                row.assignment_run_id,
                _parent_id(row),
                row.conversation_id,
                row.started_at,
            )
            for row in rows
            if row.attribution is None
        }
        stamps = await stamp_traces(db, unstamped, mapping=mapping)
        # Already attributed, only the department is missing: their attribution stands.
        attributed = [row for row in rows if row.attribution is not None]
        departments = await place_departments(
            db,
            {
                row.id: TraceRefs(
                    row.user_id,
                    row.agent_id,
                    row.assignment_run_id,
                    _parent_id(row),
                    row.conversation_id,
                    row.started_at,
                )
                for row in attributed
            },
            {row.id: (row.attributed_user_id, row.attribution) for row in attributed},
            mapping,
        )
        now = datetime.now(UTC)
        values: list[dict[str, Any]] = []
        for row in rows:
            stamp = stamps.get(row.id)
            if stamp is not None:
                values.append(
                    {
                        "trace_id": row.id,
                        "attributed_user_id": stamp.attributed_user_id,
                        "attribution": stamp.attribution,
                        "department_id": stamp.department_id,
                        "department_resolved_at": now if stamp.department_resolved else None,
                        "department_backfilled": stamp.department_resolved,
                        "department_basis": stamp.department_basis,
                        "agent_name_snapshot": stamp.agent_name_snapshot,
                    }
                )
            else:
                department_id, basis = departments.get(row.id, (None, None))
                values.append(
                    {
                        "trace_id": row.id,
                        "attributed_user_id": row.attributed_user_id,
                        "attribution": row.attribution,
                        "department_id": department_id,
                        "department_resolved_at": now,
                        "department_backfilled": True,
                        "department_basis": basis,
                        "agent_name_snapshot": None,
                    }
                )
        # The rollup lock first, before any trace row is locked (the repricing's order).
        await db.execute(text(DAILY_STATS_LOCK_SQL))
        await mark_daily_stats_stale(db, [day])
        await db.execute(_STAMP_TRACE_SQL, values)
        await db.commit()
        stamped += len(values)
        if len(rows) < _BATCH:
            break
    return stamped


async def _rebuild_covers(db: AsyncSession, day: date) -> bool:
    """Whether the rebuild of *day* replaces its rollup: it still has every trace its rows count.

    The opposite - no trace left, or a day the purge has begun to empty - is
    what ``rebuild_daily_stats`` keeps the stored rows for.
    """
    start, end = _day_bounds(day)
    traces = (
        await db.execute(
            select(func.count())
            .select_from(LLMTrace)
            .where(
                LLMTrace.source.in_(LLM_TRACE_SOURCES),
                LLMTrace.started_at >= start,
                LLMTrace.started_at < end,
            )
        )
    ).scalar_one()
    stored = (
        await db.execute(select(func.coalesce(func.sum(LLMDailyStats.trace_count), 0)).where(LLMDailyStats.date == day))
    ).scalar_one()
    return traces > 0 and traces >= stored


@dataclass(frozen=True)
class _RollupStamp:
    """What this walk writes on a rollup row: its attribution and its department."""

    attributed_user_id: uuid.UUID | None
    attribution: str | None
    department_id: uuid.UUID | None
    department_basis: str | None
    department_backfilled: bool
    agent_name_snapshot: str | None

    @classmethod
    def of(cls, row: Any) -> _RollupStamp:
        return cls(
            row.attributed_user_id,
            row.attribution,
            row.department_id,
            row.department_basis,
            row.department_backfilled,
            row.agent_name_snapshot,
        )


async def _stamp_day_rollup(db: AsyncSession, day: date, mapping: DepartmentMap, *, walked: bool, rewrite: bool) -> int:
    """Stamp the rollup rows of *day* the trace-level stamp has not reached; the rows changed.

    The department of a row is resolved when the row is attributed here, and,
    on a day of the walk (*walked*), when it was never resolved - every row on
    a *rewrite*, unless the day's rebuild replaces them: the traces tell apart
    a run started by hand from a scheduled one, a rollup row cannot. A recent
    day re-checked on every run only gets the rows a replica on the previous
    build wrote: a row resolved Unassigned stays so.
    """
    from app.services.trace_storage import DAILY_STATS_LOCK_SQL

    await db.execute(text(DAILY_STATS_LOCK_SQL))
    rows = (await db.execute(select(*LLMDailyStats.__table__.columns).where(LLMDailyStats.date == day))).all()
    if rows and rewrite:
        rewrite = not await _rebuild_covers(db, day)
    agents = await _rollup_agents(db, rows)
    stamps = {row.id: _RollupStamp.of(row) for row in rows}
    unresolved: list[Any] = []
    for row in rows:
        if row.attribution is None:
            stamps[row.id] = _attribute(row, agents.get(row.agent_id))
        elif not (rewrite or (walked and row.department_id is None and not row.department_backfilled)):
            continue
        if stamps[row.id].attributed_user_id is not None or row.agent_id is not None:
            unresolved.append(row)
    if mapping.configured and unresolved:
        await _rollup_departments(db, day, unresolved, stamps, agents, mapping)
    changed = await _write_rollup_stamps(db, rows, stamps)
    await db.commit()
    return changed


#: The trace sources whose rows, attributed to the agent's owner, a rollup reads
#: as an unattended run (a webhook's or channel bot's rows say ``agent_owner``).
_UNATTENDED_SOURCES: tuple[str, ...] = ("assignment",)


async def _rollup_agents(db: AsyncSession, rows: Sequence[Any]) -> dict[uuid.UUID, Any]:
    """The agents *rows* name that still exist: owner and name."""
    from app.models.agent import Agent

    agent_ids = sorted({row.agent_id for row in rows if row.agent_id is not None}, key=str)
    if not agent_ids:
        return {}
    found = await db.execute(select(Agent.id, Agent.user_id, Agent.name).where(Agent.id.in_(agent_ids)))
    return {agent.id: agent for agent in found.all()}


def _attribute(row: Any, agent: Any | None) -> _RollupStamp:
    """The rule a rollup row can answer alone: it carries a user and an agent, no run nor parent."""
    owner = agent.user_id if agent is not None else None
    if row.user_id is not None:
        attribution = "user"
    elif owner is not None:
        attribution = "agent_owner"
    else:
        attribution = "unknown" if row.agent_id is not None else "system"
    return replace(
        _RollupStamp.of(row),
        attributed_user_id=row.user_id or owner,
        attribution=attribution,
        agent_name_snapshot=row.agent_name_snapshot or (agent.name if agent is not None else None),
    )


async def _rollup_departments(
    db: AsyncSession,
    day: date,
    rows: Sequence[Any],
    stamps: dict[uuid.UUID, _RollupStamp],
    agents: dict[uuid.UUID, Any],
    mapping: DepartmentMap,
) -> None:
    """Resolve, in *stamps*, the department of the rollup *rows* of *day*.

    By the rule a rollup row can answer alone: it names its agent, its source,
    its person and its attribution, not its run nor its time. A row counts for
    the carrier of its agent (``agent_carriers``), else its accountable owner
    (``agent_ownership``, the rule of the trace stamp), as the day began: a
    carrier set or a transfer during the day leaves that day as it was. A row
    of a built-in agent nobody carries, attributed to the row's owner, or an assignment row whose person is that owner, counts for the
    cost department (``attribution.cost_departments``), and every other row
    for its person's. On a day the purge emptied, a run a person started by
    hand therefore reads as unattended.
    """
    start, _end = _day_bounds(day)
    usage = {row.id: (row.agent_id, start) for row in rows if row.agent_id is not None}
    carried = await agent_carriers.carriers(db, usage)
    owners = await accountable_owners(db, usage)
    cost = await cost_departments(db, sorted(agents, key=str))
    people = await resolve_user_departments(
        db,
        [
            person
            for row in rows
            if (person := carried.get(row.id) or owners.get(row.id) or stamps[row.id].attributed_user_id) is not None
        ],
        mapping,
    )
    for row in rows:
        stamp = stamps[row.id]
        owner = owners.get(row.id)
        if row.id in carried:
            department_id, basis = people.get(carried[row.id]), BASIS_CARRIER
        elif owner is not None:
            department_id, basis = people.get(owner), BASIS_OWNER
        elif stamp.attributed_user_id is None:
            continue
        else:
            department_id, basis = people.get(stamp.attributed_user_id), BASIS_PERSON
            agent = agents.get(row.agent_id)
            unattended = stamp.attribution == "agent_owner" or (
                row.source in _UNATTENDED_SOURCES
                and agent is not None
                and agent.user_id is not None
                and stamp.attributed_user_id == agent.user_id
            )
            if unattended:
                department_id, basis = cost.get(row.agent_id, (department_id, BASIS_OWNER))
        stamps[row.id] = replace(stamp, department_id=department_id, department_basis=basis, department_backfilled=True)


async def _write_rollup_stamps(db: AsyncSession, rows: Sequence[Any], stamps: dict[uuid.UUID, _RollupStamp]) -> int:
    """Write the *stamps* of a day's *rows* (all of them); the rows changed, folded ones included.

    The stamp is part of the rollup's unique key, so rows that differed only
    by it can reach the same one: they are folded into one row, a row that
    already held the key without changing included. The others are deleted
    before any row moves. No move then meets a key still held: the department
    follows from the rest of the key, so a row on the key another one reaches
    either stays there or was folded with it.
    """
    groups: dict[tuple[Any, ...], list[Any]] = {}
    for row in rows:
        stamp = stamps[row.id]
        key = (
            row.agent_id,
            row.user_id,
            row.model,
            row.source,
            stamp.attributed_user_id,
            stamp.attribution,
            stamp.department_id,
            stamp.department_basis,
        )
        groups.setdefault(key, []).append(row)
    changed = 0
    moves: list[dict[str, Any]] = []
    folds: list[tuple[uuid.UUID, dict[str, Any]]] = []
    folded: list[uuid.UUID] = []
    for members in groups.values():
        moved = {row.id for row in members if stamps[row.id] != _RollupStamp.of(row)}
        if not moved:
            continue
        changed += len(moved)
        kept = min(members, key=lambda row: (row.id in moved, str(row.id)))
        stamp = stamps[kept.id]
        if len(members) > 1:
            folded.extend(row.id for row in members if row.id != kept.id)
            folds.append((kept.id, fold_rollup_figures(members)))
            names = [name for name in (stamps[row.id].agent_name_snapshot for row in members) if name]
            stamp = replace(
                stamp,
                department_backfilled=any(stamps[row.id].department_backfilled for row in members),
                agent_name_snapshot=max(names, default=None),
            )
        moves.append({"row_id": kept.id, **asdict(stamp)})
    if folded:
        await db.execute(
            delete(LLMDailyStats).where(LLMDailyStats.id.in_(folded)).execution_options(synchronize_session=False)
        )
    if moves:
        await db.execute(_STAMP_ROLLUP_SQL, moves)
    for row_id, figures in folds:
        await db.execute(
            update(LLMDailyStats)
            .where(LLMDailyStats.id == row_id)
            .values(**figures)
            .execution_options(synchronize_session=False)
        )
    return changed


def _weighted_mean(pairs: Iterable[tuple[float | None, int]]) -> float | None:
    known = [(float(value), weight) for value, weight in pairs if value is not None and weight > 0]
    total = sum(weight for _value, weight in known)
    return sum(value * weight for value, weight in known) / total if total else None


def fold_rollup_figures(rows: Sequence[Any]) -> dict[str, Any]:
    """The figures of one ``llm_daily_stats`` row standing for *rows*.

    Counters, tokens, cost and the duration histogram add. The average duration
    is weighted by the timed traces (the histogram's count). Approximate, for
    want of the traces: the percentiles, read from the merged histogram; and
    the feedback, weighted by the traces of the rows holding a score (the
    ratings are not counted), as the read path weighs it. A timed row written
    before the histogram existed leaves none on the result - a partial one
    would read as exact - and trace-weighted means instead.
    """
    histograms = [normalize_histogram(row.duration_histogram) for row in rows]
    timed = [row.avg_duration_ms is not None for row in rows]
    complete = all(histogram or not has for histogram, has in zip(histograms, timed, strict=True))
    merged = merge_histograms(histogram for histogram in histograms if histogram) if complete else {}
    weights = [
        sum(histogram.values()) if histogram else row.trace_count
        for row, histogram in zip(rows, histograms, strict=True)
    ]
    costs = [row.total_cost for row in rows if row.total_cost is not None]
    figures: dict[str, Any] = {
        column: sum(getattr(row, column) for row in rows)
        for column in (
            "trace_count",
            "error_count",
            "total_input_tokens",
            "total_output_tokens",
            "total_cached_input_tokens",
        )
    }
    figures["total_cost"] = sum(costs) if costs else None
    figures["avg_duration_ms"] = _weighted_mean(
        (row.avg_duration_ms, weight) for row, weight in zip(rows, weights, strict=True)
    )
    for column, quantile in (("p50_duration_ms", 0.5), ("p95_duration_ms", 0.95)):
        figures[column] = (
            percentile_from_histogram(merged, quantile)
            if merged
            else _weighted_mean((getattr(row, column), weight) for row, weight in zip(rows, weights, strict=True))
        )
    # SQL NULL: a plain None is stored as the JSON null.
    figures["duration_histogram"] = encode_histogram(merged) or null()
    figures["avg_feedback_score"] = _weighted_mean((row.avg_feedback_score, row.trace_count) for row in rows)
    return figures


async def _advance(
    db: AsyncSession,
    *,
    cursor: date | None,
    rewrite_before: datetime | None,
    walked_to: date | None,
    completed_at: datetime | None = None,
) -> bool:
    """Commit where the walk stands; False, writing nothing, when it was restarted since *cursor* was read.

    A restart (:func:`restart_walk`) committed while a step runs moves the
    cursor back or the rewrite forward: this step must not write over it.
    """
    state = await _state(db, lock=True)
    if (state.cursor_date, state.department_rewrite_before) != (cursor, rewrite_before):
        await db.rollback()
        return False
    state.cursor_date = walked_to
    if completed_at is not None:
        state.completed_at = completed_at
        # Every department resolved before it was resolved again on the way.
        state.department_rewrite_before = None
        state.department_rewrite_from = None
    await db.commit()
    return True


async def run_attribution_backfill(
    db: AsyncSession,
    *,
    max_days: int = _DAYS_PER_RUN,
    budget_seconds: float = _BUDGET_SECONDS,
    now: datetime | None = None,
) -> BackfillResult:
    """One step of the walk: the recent days, then older ones - up to *max_days*, while
    *budget_seconds* last (one day at least). Commits, the cursor after each walked
    day: a failure keeps the days before it. Never raises."""
    result = BackfillResult()
    now = now or datetime.now(UTC)
    today = now.date()
    started = time.monotonic()
    try:
        state = await _state(db)
        cursor, completed, rewrite_before = state.cursor_date, state.completed_at, state.department_rewrite_before
        rewrite_from = state.department_rewrite_from if rewrite_before is not None else None
        await db.commit()
        mapping = await load_department_map(db, fresh=True)
        oldest = await _oldest_day(db)
        if rewrite_from is not None and oldest is not None:
            # A bounded re-attribution: the walk stops at its first day.
            oldest = max(oldest, rewrite_from)
        candidates: list[date] = []
        if completed is None and oldest is not None:
            start = (cursor - timedelta(days=1)) if cursor else today
            candidates = [
                day for day in (start - timedelta(days=offset) for offset in range(max_days)) if day >= oldest
            ]
        for day in (today - timedelta(days=offset) for offset in range(_RECHECK_DAYS)):
            result.traces += await _stamp_day_traces(db, day, mapping, rewrite_before)
            result.rollup_rows += await _stamp_day_rollup(db, day, mapping, walked=False, rewrite=False)
            result.days += 1
        current = True
        for index, day in enumerate(candidates):
            if index and time.monotonic() - started > budget_seconds:
                break
            result.traces += await _stamp_day_traces(db, day, mapping, rewrite_before)
            result.rollup_rows += await _stamp_day_rollup(
                db, day, mapping, walked=True, rewrite=rewrite_before is not None
            )
            result.days += 1
            current = await _advance(db, cursor=cursor, rewrite_before=rewrite_before, walked_to=day)
            if not current:
                break
            cursor = day
        if (
            current
            and completed is None
            and (oldest is None or not candidates or (cursor is not None and cursor <= oldest))
        ):
            result.completed = await _advance(
                db, cursor=cursor, rewrite_before=rewrite_before, walked_to=cursor, completed_at=now
            )
    except Exception as exc:
        await db.rollback()
        logger.error("Trace attribution backfill failed: %s", format_exception_message(exc), exc_info=True)
        return result
    if result.traces or result.rollup_rows:
        logger.info(
            "Trace attribution backfill stamped %d trace(s) and %d rollup row(s) over %d day(s)%s",
            result.traces,
            result.rollup_rows,
            result.days,
            " - history done" if result.completed else "",
        )
    return result
