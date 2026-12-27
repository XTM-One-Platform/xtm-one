"""The cost of cut runs against a real PostgreSQL (xtm-one #6985).

* the traces stored at cost 0 before the fix are repaired once, from the costs
  their spans already hold, and the rollups of their days follow;
* a run cut before any call reported a usage counts among the unknown costs.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.llm_model_price import LLMModelPrice
from app.models.llm_trace import LLMDailyStats, LLMSpan, LLMTrace
from app.models.user import User
from app.services import langfuse_tracing as lft
from app.services.trace_storage import aggregate_daily_stats
from app.services.tracing import interrupted_cost_repair as repair
from app.services.tracing.span_usage import COST_BASIS_KEY
from tests.scratch_database import scratch_database

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_TABLES = [table for table in Base.metadata.sorted_tables if table.name != "embeddings"]


class _Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool | None:
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def eval(self, _script: str, _numkeys: int, key: str, token: str) -> int:
        return int(self.data.get(key) == token and self.data.pop(key) is not None)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    fake = _Redis()

    async def _client() -> _Redis:
        return fake

    monkeypatch.setattr("app.core.redis.redis_client", _client)
    return fake


@pytest.fixture
async def sessions() -> AsyncIterator[Any]:
    async with scratch_database("interrupted_cost", tables=_TABLES, extensions=("vector",)) as db:
        async with db.engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO platform_settings (id, created_at, updated_at) VALUES (:id, now(), now())"),
                {"id": str(uuid.uuid4())},
            )
        yield db.sessions


NOW = datetime.now(UTC)


def _noon(days_ago: int) -> datetime:
    return (NOW - timedelta(days=days_ago)).replace(hour=12, minute=0, second=0, microsecond=0)


def _trace(started_at: datetime, *, cost: str | None = "0", tokens: int | None = None, **fields: Any) -> LLMTrace:
    return LLMTrace(
        id=uuid.uuid4(),
        source="assignment",
        name="run",
        model="big",
        started_at=started_at,
        total_cost=None if cost is None else Decimal(cost),
        input_tokens=tokens,
        output_tokens=tokens and 0,
        total_tokens=tokens,
        **fields,
    )


def _span(trace: LLMTrace, cost: str | None, tokens: int | None = 1_000, kind: str = "GENERATION") -> LLMSpan:
    return LLMSpan(
        trace_id=trace.id,
        type=kind,
        name="call",
        model="big",
        started_at=trace.started_at,
        input_cost=None if cost is None else Decimal(cost),
        output_cost=None if cost is None else Decimal(0),
        total_cost=None if cost is None else Decimal(cost),
        usage_details=None if tokens is None else {"input": tokens, "output": 10, "total": tokens + 10},
    )


async def _store(sessions: Any, traces: list[LLMTrace], spans: list[LLMSpan], days: list[date]) -> None:
    async with sessions() as db:
        db.add_all(traces)
        await db.flush()
        db.add_all(spans)
        await db.commit()
        for day in days:
            assert await aggregate_daily_stats(db, target_date=day) > 0


async def _rollup_cost(sessions: Any, day: date) -> Decimal:
    async with sessions() as db:
        value = await db.scalar(select(func.sum(LLMDailyStats.total_cost)).where(LLMDailyStats.date == day))
        return Decimal(value or 0)


async def _run(sessions: Any, now: datetime = NOW) -> repair.RepairResult:
    async with sessions() as db:
        return await repair.run_interrupted_cost_repair(db, now=now)


async def test_the_repair_sums_the_stored_calls_and_rebuilds_the_days(sessions: Any, redis: _Redis) -> None:
    old, recent = _noon(6), _noon(3)
    cut = _trace(old, metadata_json={"kind": "run_interrupted", "rollup": {"generations": 3}}, status="error")
    recent_cut = _trace(recent, status="error")
    part_priced = _trace(recent, status="error")
    no_call = _trace(old)
    purged = _trace(old, metadata_json={"rollup": {"generations": 4}})
    normal = _trace(old, cost="2", tokens=500)
    spans = [
        # Not the price list's figures: what was stored is summed, never priced again.
        _span(cut, "1.25"),
        _span(cut, "0.75", tokens=2_000),
        _span(cut, None, tokens=None),
        _span(recent_cut, "3"),
        _span(part_priced, "1"),
        # It reported its usage, but its model had no price.
        _span(part_priced, None),
        _span(no_call, None, tokens=None, kind="TOOL"),
        _span(normal, "9"),
    ]
    days = [old.date(), recent.date()]
    await _store(sessions, [cut, recent_cut, part_priced, no_call, purged, normal], spans, days)
    assert await _rollup_cost(sessions, old.date()) == 2

    result = await _run(sessions)
    assert (result.traces, result.cost, result.without_spans, result.done) == (3, Decimal(6), 1, False)

    async with sessions() as db:
        rows = {row.id: row for row in (await db.execute(select(LLMTrace))).scalars()}
    fixed = rows[cut.id]
    assert fixed.total_cost == 2
    assert (fixed.input_tokens, fixed.output_tokens, fixed.total_tokens) == (3_000, 20, 3_020)
    assert fixed.metadata_json["kind"] == "run_interrupted"
    assert fixed.metadata_json[COST_BASIS_KEY] == {
        "source": "stored_model_calls",
        "model_calls": 3,
        "calls_without_usage": 1,
        "lower_bound": True,
    }
    assert rows[recent_cut.id].total_cost == 3
    assert rows[recent_cut.id].metadata_json[COST_BASIS_KEY]["lower_bound"] is False
    assert rows[part_priced.id].total_cost == 1
    assert rows[part_priced.id].metadata_json[COST_BASIS_KEY]["lower_bound"] is True
    assert (rows[no_call.id].total_cost, rows[no_call.id].metadata_json) == (0, None)
    assert rows[purged.id].total_cost == 0
    assert (rows[normal.id].total_cost, rows[normal.id].total_tokens) == (2, 500)
    assert await _rollup_cost(sessions, old.date()) == 4
    assert await _rollup_cost(sessions, recent.date()) == 4

    # A second step, and a walk whose cursor was lost, change nothing.
    assert (await _run(sessions)).traces == 0
    redis.data.clear()
    assert (await _run(sessions)).traces == 0
    assert await _rollup_cost(sessions, old.date()) == 4


async def test_the_repair_resumes_and_ends_after_the_rolling_deploy(
    sessions: Any, redis: _Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _trace(_noon(8)), _trace(_noon(5))
    await _store(sessions, [first, second], [_span(first, "1"), _span(second, "1")], [])
    walked: list[date] = []
    real = repair.repair_day

    async def _stops_after_one(db: Any, day: date) -> tuple[int, Decimal]:
        if walked and len(walked) == 1:
            walked.append(day)
            raise RuntimeError("worker stopped")
        walked.append(day)
        return await real(db, day)

    monkeypatch.setattr(repair, "repair_day", _stops_after_one)
    await _run(sessions)
    assert json.loads(redis.data[repair.STATE_KEY])["cursor"] == _noon(8).date().isoformat()
    assert repair.CLAIM_KEY not in redis.data

    result = await _run(sessions)
    # From the day after the cursor, oldest first.
    assert walked[2] == _noon(7).date() and result.traces == 1 and not result.done

    # A replica of the previous build wrote one more on the day of the deploy.
    late = _trace(NOW - timedelta(seconds=1))
    await _store(sessions, [late], [_span(late, "2")], [])
    done = await _run(sessions, now=NOW + timedelta(days=3))
    assert (done.traces, done.done) == (1, True)
    state = json.loads(redis.data[repair.STATE_KEY])
    assert (state["traces"], Decimal(state["cost"])) == (3, Decimal(4))
    walked.clear()
    assert (await _run(sessions, now=NOW + timedelta(days=3))).done and not walked


async def test_a_claimed_repair_is_left_to_its_owner(sessions: Any, redis: _Redis) -> None:
    cut = _trace(_noon(2))
    await _store(sessions, [cut], [_span(cut, "1")], [])
    redis.data[repair.CLAIM_KEY] = "another process"
    assert (await _run(sessions)).traces == 0
    assert redis.data[repair.CLAIM_KEY] == "another process"


async def test_a_run_cut_during_its_first_call_counts_as_an_unknown_cost(
    sessions: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.builtin_tools import build_platform_insights_tools
    from app.services.tracing.local_sink import LocalPGSink

    submitted: list[Any] = []
    monkeypatch.setattr(lft, "_OPEN_TRACES", {})
    monkeypatch.setattr(
        "app.services.tracing.dispatcher.submit_trace_for_flush", lambda trace, spans: submitted.append((trace, spans))
    )
    for usage in ({"input_tokens": 1_000_000, "output_tokens": 1_000}, None):
        ctx = lft._register_open_trace(
            {
                "trace": None,
                "generation": None,
                "client": None,
                "parent_ctx": None,
                "metadata": {},
                "local_trace_id": uuid.uuid4(),
                "local_source": "assignment",
                "local_name": "run",
                "local_metadata": {},
                "local_model": "big",
                "local_spans": [],
                "local_span_counter": 0,
                "local_started_at": datetime.now(UTC) - timedelta(minutes=1),
            }
        )
        call = lft._build_local_span_context(ctx, span_type="GENERATION", name="call", input_payload=None)
        call["parent_ctx"] = ctx
        lft.end_generation(call, usage=usage, model="big")
        lft.end_trace(ctx, error="cancelled")

    async with sessions() as db:
        db.add(
            LLMModelPrice(
                provider="p",
                model_id="big",
                input_price_per_1m=Decimal(4),
                output_price_per_1m=Decimal(20),
                effective_from=date(2026, 1, 1),
            )
        )
        admin = User(email="admin@example.test", hashed_password="x", full_name="Admin", is_active=True, role="admin")
        db.add(admin)
        await db.commit()
        admin_id = str(admin.id)
    sink = LocalPGSink(session_factory=sessions)
    for trace, spans in submitted:
        await sink.flush_trace(trace, spans)
    assert sink.tracing_errors == 0

    async with sessions() as db:
        rows = {row.id: row for row in (await db.execute(select(LLMTrace))).scalars()}
    priced, unknown = (rows[trace.id] for trace, _ in submitted)
    assert (priced.total_cost, priced.total_tokens) == (Decimal("4.02"), 1_001_000)
    assert (unknown.total_cost, unknown.total_tokens) == (None, None)

    monkeypatch.setattr("app.core.database.async_session", sessions)
    _defs, executor = build_platform_insights_tools(admin_id, chart_sink=[])
    handler: Any = executor.handler("query_platform_analytics")
    result = json.loads(str(await handler(metric="cost", period="7d")))
    assert result["totals"]["total_cost"] == pytest.approx(4.02)
    assert result["unknown_cost_trace_count"] == 1
    caveat = next(c for c in result["caveats"] if "no known cost" in c)
    # Nothing to price nor to reprice: the caveat asks the administrator for neither.
    assert "1 cut before a model call reported its usage" in caveat
    assert "administrator" not in caveat and "repriced" not in caveat
