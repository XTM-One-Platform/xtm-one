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

"""One-time repair of the cut runs stored at cost 0 (#6985).

Until #6985 a turn or a run that ended on an error, a cancel or a process stop
was stored with a cost of 0 and no token count, whatever its model calls cost.
Those calls kept their own cost on their spans. This walk gives each such trace
the SUM of the costs already stored on its spans: nothing is priced again, so
a tariff changed since never rewrites the past.

Touched: a trace at cost 0 with no token count that holds a priced model call.
Left alone: a trace with no model call (its cost IS 0), and one whose spans are
gone while its rollup says it made calls - there is nothing left to add up, and
the log counts them. ``metadata.cost_basis`` says what was done and whether the
sum is a lower bound (``span_usage``).

It runs from the trace maintenance in bounded steps, OLDEST day first: a check
that compares a window with the one before it (``health.signals.cost_crossed``)
then sees the earlier window rise first, never the later one alone. Each batch
commits with the record of the rollup it makes stale, and the day's rollup is
rebuilt before the next day. The cursor is kept in Redis; losing it walks the
days again, which finds nothing left to repair.

The walk ends a day after it started, once the last days were read complete: a
replica still on the previous build writes such traces during a rolling deploy.

PostgreSQL only, and ClickHouse needs nothing: its sink has no price table and
stores no cost at all (NULL), so no trace was ever written there at cost 0, and
PostgreSQL is written beside it.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, literal, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.llm_trace import LLM_TRACE_SOURCES, LLMSpan, LLMTrace
from app.services.tracing.span_usage import COST_BASIS_KEY, SOURCE_STORED_CALLS, usage_from_generations

logger = logging.getLogger(__name__)

STATE_KEY = "llm_traces:interrupted_cost_repair:6985"
#: Held by the one process walking; a crashed owner's claim lapses.
CLAIM_KEY = "llm_traces:interrupted_cost_repair_claim:6985"
_CLAIM_TTL_SECONDS = 600
_BUDGET_SECONDS = 20.0
_BATCH = 200


@dataclass(slots=True)
class RepairResult:
    traces: int = 0
    cost: Decimal = Decimal(0)
    without_spans: int = 0
    done: bool = False


def _at_zero(day: date) -> tuple[Any, ...]:
    """The traces of *day* stored at cost 0 with no token count."""
    start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    return (
        # The (source, started_at) index bounds the read to the day.
        LLMTrace.source.in_(LLM_TRACE_SOURCES),
        LLMTrace.started_at >= start,
        LLMTrace.started_at < start + timedelta(days=1),
        LLMTrace.total_cost == 0,
        LLMTrace.input_tokens.is_(None),
        LLMTrace.output_tokens.is_(None),
        LLMTrace.total_tokens.is_(None),
    )


def _merged_metadata(basis: dict[str, Any]) -> Any:
    stored = case(
        (func.jsonb_typeof(LLMTrace.metadata_json) == "object", LLMTrace.metadata_json),
        else_=literal({}, JSONB),
    )
    return stored.op("||")(literal({COST_BASIS_KEY: basis}, JSONB))


async def _count_without_spans(db: AsyncSession, day: date) -> int:
    """The traces of *day* at cost 0 whose rollup counts model calls no stored span holds any more."""
    generations = LLMTrace.metadata_json["rollup"]["generations"].astext
    held = select(LLMSpan.id).where(LLMSpan.trace_id == LLMTrace.id, LLMSpan.type == "GENERATION").exists()
    return int(
        await db.scalar(
            select(func.count(LLMTrace.id)).where(*_at_zero(day), generations.is_not(None), generations != "0", ~held)
        )
        or 0
    )


async def repair_day(db: AsyncSession, day: date) -> tuple[int, Decimal]:
    """Repair the traces of *day*, a commit per batch; how many, and the cost they gained."""
    from app.services.trace_storage import mark_daily_stats_stale
    from app.services.tracing.local_sink import _cached_input_tokens

    priced = (
        select(LLMSpan.id)
        .where(LLMSpan.trace_id == LLMTrace.id, LLMSpan.type == "GENERATION", LLMSpan.total_cost > 0)
        .exists()
    )
    repaired, gained = 0, Decimal(0)
    last_id: uuid.UUID | None = None
    while True:
        query = select(LLMTrace.id).where(*_at_zero(day), priced).order_by(LLMTrace.id).limit(_BATCH)
        if last_id is not None:
            query = query.where(LLMTrace.id > last_id)
        ids = list((await db.execute(query)).scalars())
        if not ids:
            await db.rollback()
            return repaired, gained
        last_id = ids[-1]
        calls: dict[uuid.UUID, list[Any]] = defaultdict(list)
        for span in (
            await db.execute(
                select(
                    LLMSpan.trace_id,
                    LLMSpan.type,
                    LLMSpan.model,
                    LLMSpan.usage_details,
                    LLMSpan.input_cost,
                    LLMSpan.output_cost,
                    LLMSpan.total_cost,
                ).where(LLMSpan.trace_id.in_(ids), LLMSpan.type == "GENERATION")
            )
        ).all():
            calls[span.trace_id].append(span)
        # The rollup lock before any trace row is locked, like the repricing.
        await mark_daily_stats_stale(db, [day])
        for trace_id in ids:
            spans = calls[trace_id]
            usage = usage_from_generations(spans)
            if usage is None:
                continue
            total = sum((Decimal(span.total_cost or 0) for span in spans), Decimal(0))
            # A call stored without a cost (no usage, or a model with no price) is missing from the sum.
            basis = usage.cost_basis(SOURCE_STORED_CALLS, may_miss_calls=any(s.total_cost is None for s in spans))
            changed: Any = await db.execute(
                update(LLMTrace)
                # Still at 0: a concurrent walk may have repaired it.
                .where(LLMTrace.id == trace_id, LLMTrace.total_cost == 0)
                .values(
                    input_cost=sum((Decimal(span.input_cost or 0) for span in spans), Decimal(0)),
                    output_cost=sum((Decimal(span.output_cost or 0) for span in spans), Decimal(0)),
                    total_cost=total,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    total_tokens=usage.total_tokens,
                    cached_input_tokens=_cached_input_tokens(usage.usage_details),
                    metadata_json=_merged_metadata(basis),
                )
                .execution_options(synchronize_session=False)
            )
            if changed.rowcount:
                repaired += 1
                gained += total
        await db.commit()


async def _walk(db: AsyncSession, redis: Any, now: datetime) -> RepairResult:
    from app.services.trace_storage import latest_complete_day, rebuild_daily_stats
    from app.services.tracing.read_store import oldest_trace_started_at
    from app.services.tracing.repricing import _rollup_window

    result = RepairResult()
    raw = await redis.get(STATE_KEY)
    state: dict[str, Any] = json.loads(raw) if raw else {"started": now.date().isoformat()}
    if state.get("done"):
        result.done = True
        return result
    started = date.fromisoformat(state["started"])
    last = started + timedelta(days=1)
    # Until *last* is complete, the days a replica of the previous build may
    # still write to are read at each step and never counted as walked.
    settled = latest_complete_day(now) >= last
    oldest = await oldest_trace_started_at(db)
    window = await _rollup_window(db, now)
    await db.rollback()
    day = oldest.astimezone(UTC).date() if oldest else last + timedelta(days=1)
    if state.get("cursor"):
        day = max(day, date.fromisoformat(state["cursor"]) + timedelta(days=1))
    clock = time.monotonic()
    while day <= min(last, now.date()):
        if time.monotonic() - clock > _BUDGET_SECONDS:
            return result
        traces, cost = await repair_day(db, day)
        if traces:
            await rebuild_daily_stats(db, day, now=now, expired_before=window.expired_before)
        result.traces += traces
        result.cost += cost
        state["traces"] = int(state.get("traces") or 0) + traces
        state["cost"] = str(Decimal(state.get("cost") or 0) + cost)
        if settled or day < started - timedelta(days=1):
            missing = await _count_without_spans(db, day)
            await db.rollback()
            result.without_spans += missing
            state["without_spans"] = int(state.get("without_spans") or 0) + missing
            state["cursor"] = day.isoformat()
        await redis.set(STATE_KEY, json.dumps(state))
        day += timedelta(days=1)
    if settled:
        state["done"] = now.isoformat()
        await redis.set(STATE_KEY, json.dumps(state))
        result.done = True
        logger.info(
            "Interrupted run cost repair done: %d trace(s) repaired from their stored calls, %s USD added; "
            "%d trace(s) left at 0, their calls no longer stored",
            state.get("traces") or 0,
            state.get("cost") or "0",
            state.get("without_spans") or 0,
        )
    elif result.traces:
        logger.info("Interrupted run cost repair: %d trace(s), %s USD added in this step", result.traces, result.cost)
    return result


async def run_interrupted_cost_repair(db: AsyncSession, *, now: datetime | None = None) -> RepairResult:
    """One bounded step of the repair, by one process at a time; nothing once it is done. Never raises."""
    from app.services.trace_storage import _RELEASE_IF_OWNER_LUA

    try:
        from app.core.redis import redis_client

        redis: Any = await redis_client()
        token = uuid.uuid4().hex
        if not await redis.set(CLAIM_KEY, token, nx=True, ex=_CLAIM_TTL_SECONDS):
            return RepairResult()
        try:
            return await _walk(db, redis, now or datetime.now(UTC))
        finally:
            await redis.eval(_RELEASE_IF_OWNER_LUA, 1, CLAIM_KEY, token)
    except Exception as exc:
        await db.rollback()
        logger.error("Interrupted run cost repair error: %s", format_exception_message(exc), exc_info=True)
        return RepairResult()
