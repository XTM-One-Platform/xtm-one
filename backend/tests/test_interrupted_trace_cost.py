"""A run cut before its end costs what its model calls cost (xtm-one #6985).

Its end hands ``end_trace`` no usage, and the trace was stored at cost 0 with
no token count while its spans carried every call's usage.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest

from app.llm.base import USAGE_PARTS_KEY
from app.services import langfuse_tracing as lft
from app.services.tracing import background_run
from app.services.tracing.cost_calculator import ModelPrice, calculate_costs
from app.services.tracing.local_sink import _cached_input_tokens, _price_usage_parts
from app.services.tracing.span_usage import COST_BASIS_KEY
from app.tools.agent_loop import add_call_usage


def _price(model: str, input_price: str, output_price: str) -> ModelPrice:
    from datetime import date

    return ModelPrice(
        provider="p",
        model_id=model,
        model_pattern=None,
        input_price_per_1m=Decimal(input_price),
        output_price_per_1m=Decimal(output_price),
        cache_read_price_per_1m=Decimal("0.4"),
        cache_write_price_per_1m=Decimal("5"),
        effective_from=date(2026, 1, 1),
        is_custom=False,
    )


PRICES = {"big": _price("big", "4", "20"), "small": _price("small", "1", "5")}


async def _resolve(model: str | None) -> ModelPrice | None:
    return PRICES.get(model or "")


async def _row_cost(trace: Any) -> Decimal | None:
    """The trace's cost as ``LocalPGSink`` computes it."""
    parts = (trace.usage_details or {}).get(USAGE_PARTS_KEY)
    if isinstance(parts, list):
        return (await _price_usage_parts(parts, trace.model, _resolve))["total_cost"]
    return calculate_costs(trace.usage_details, await _resolve(trace.model))["total_cost"]


async def _span_cost(trace: Any, spans: list[Any]) -> Decimal:
    total = Decimal(0)
    for span in spans:
        if span.type == "GENERATION":
            total += calculate_costs(span.usage_details, await _resolve(span.model or trace.model))["total_cost"] or 0
    return total


def _root(parent: dict[str, Any] | None = None, model: str | None = "big") -> dict[str, Any]:
    return lft._register_open_trace(
        {
            "trace": None,
            "generation": None,
            "client": None,
            "parent_ctx": parent,
            "metadata": {},
            "local_trace_id": uuid.uuid4(),
            "local_source": "agent-chat",
            "local_name": "turn",
            "local_metadata": {"source": "agent-chat"},
            "local_model": model,
            "local_spans": [],
            "local_span_counter": 0,
        }
    )


def _call(ctx: dict[str, Any], usage: dict[str, Any] | None, *, model: str = "big", error: str | None = None) -> None:
    generation = lft._build_local_span_context(ctx, span_type="GENERATION", name="call", input_payload=None)
    generation["parent_ctx"] = ctx
    lft.end_generation(generation, usage=usage, model=model, error=error)


@pytest.fixture(autouse=True)
def submitted(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    monkeypatch.setattr(lft, "_OPEN_TRACES", {})
    out: list[Any] = []
    monkeypatch.setattr(
        "app.services.tracing.dispatcher.submit_trace_for_flush", lambda trace, spans: out.append((trace, spans))
    )
    return out


@pytest.mark.asyncio
async def test_a_cancelled_turn_costs_what_its_call_cost(submitted: list[Any]) -> None:
    ctx = _root()
    _call(ctx, {"input_tokens": 1_000_000, "output_tokens": 1_000})
    lft.end_trace(ctx, error="cancelled")
    trace, _ = submitted[0]
    assert await _row_cost(trace) == Decimal("4.02")
    assert (trace.input_tokens, trace.output_tokens, trace.total_tokens) == (1_000_000, 1_000, 1_001_000)
    assert trace.metadata[COST_BASIS_KEY] == {
        "source": "model_calls",
        "model_calls": 1,
        "calls_without_usage": 0,
        "lower_bound": False,
    }


@pytest.mark.asyncio
async def test_a_process_stop_keeps_the_known_calls_and_says_the_cost_is_a_lower_bound(submitted: list[Any]) -> None:
    ctx = _root()
    _call(ctx, {"input_tokens": 1_000_000, "output_tokens": 0})
    _call(ctx, {"input_tokens": 500_000, "output_tokens": 0})
    # The call in flight when the process stops.
    lft._build_local_span_context(ctx, span_type="GENERATION", name="call", input_payload=None)
    assert await lft.close_open_traces_on_shutdown("worker_stopped") == 1
    trace, spans = submitted[0]
    assert len(spans) == 3
    assert await _row_cost(trace) == Decimal("6")
    basis = trace.metadata[COST_BASIS_KEY]
    assert (basis["model_calls"], basis["calls_without_usage"], basis["lower_bound"]) == (3, 1, True)


@pytest.mark.asyncio
async def test_each_call_is_priced_at_the_model_that_served_it(submitted: list[Any]) -> None:
    ctx = _root()
    _call(ctx, {"input_tokens": 1_000_000, "output_tokens": 1_000, "cache_read_input_tokens": 200_000})
    _call(
        ctx,
        {"prompt_tokens": 1_000_000, "completion_tokens": 10_000, "prompt_tokens_details": {"cached_tokens": 400_000}},
        model="small",
    )
    lft.end_trace(ctx, error="boom")
    trace, spans = submitted[0]
    assert await _row_cost(trace) == await _span_cost(trace, spans)
    # The cache tokens count once, whichever convention reported them.
    assert trace.input_tokens == 1_200_000 + 1_000_000
    assert _cached_input_tokens(trace.usage_details) == 600_000


@pytest.mark.asyncio
async def test_calls_that_reported_nothing_make_the_cost_unknown_not_zero(submitted: list[Any]) -> None:
    ctx = _root()
    _call(ctx, None, error="connection reset")
    _call(ctx, {"input_tokens": 0, "output_tokens": 0})
    lft.end_trace(ctx, error="boom")
    trace, _ = submitted[0]
    assert await _row_cost(trace) is None
    assert (trace.input_tokens, trace.output_tokens, trace.total_tokens) == (None, None, None)
    assert _cached_input_tokens(trace.usage_details) is None
    assert trace.metadata[COST_BASIS_KEY]["lower_bound"] is False


@pytest.mark.asyncio
async def test_a_turn_with_no_model_call_costs_zero(submitted: list[Any]) -> None:
    ctx = _root()
    tool = lft._build_local_span_context(ctx, span_type="TOOL", name="search", input_payload=None)
    tool["parent_ctx"] = ctx
    lft.end_tool_span(tool, output="x")
    lft.end_trace(ctx, error="refused before any call")
    trace, _ = submitted[0]
    assert await _row_cost(trace) == 0
    assert COST_BASIS_KEY not in trace.metadata


@pytest.mark.asyncio
async def test_the_segments_of_a_resumed_run_add_up_to_their_own_calls(submitted: list[Any]) -> None:
    first = _root()
    _call(first, {"input_tokens": 1_000_000, "output_tokens": 0})
    await lft.close_open_traces_on_shutdown("worker_stopped")
    second = _root()
    _call(second, {"input_tokens": 250_000, "output_tokens": 0})
    lft.end_trace(second, output="done", usage={"input_tokens": 250_000, "output_tokens": 0}, model="big")
    costs = [await _row_cost(trace) for trace, _ in submitted]
    assert costs == [Decimal("4"), Decimal("1")]
    assert costs == [await _span_cost(trace, spans) for trace, spans in submitted]


@pytest.mark.asyncio
async def test_a_sub_agent_with_its_own_trace_is_not_added_to_its_parent(submitted: list[Any]) -> None:
    parent = _root()
    _call(parent, {"input_tokens": 1_000_000, "output_tokens": 0})
    consult = lft._build_local_span_context(parent, span_type="TOOL", name="consult_agent", input_payload=None)
    consult["parent_ctx"] = parent
    child = _root(parent=consult)
    _call(child, {"input_tokens": 500_000, "output_tokens": 0})
    lft.end_trace(child, error="cancelled")
    lft.end_trace(parent, error="cancelled")
    (child_trace, _), (parent_trace, _) = submitted
    assert await _row_cost(child_trace) == Decimal("2")
    assert await _row_cost(parent_trace) == Decimal("4")
    assert child_trace.parent_trace_id == parent_trace.id


@pytest.mark.asyncio
async def test_an_outer_generation_is_not_counted_with_the_calls_inside_it(submitted: list[Any]) -> None:
    ctx = _root()
    updates: list[dict[str, Any]] = []

    class _Outer:
        def update(self, **kwargs: Any) -> None:
            updates.append(kwargs)

        def end(self) -> None:
            return None

    ctx["generation"] = _Outer()
    _call(ctx, {"input_tokens": 1_000_000, "output_tokens": 0})
    lft.end_trace(ctx, error="cancelled")
    trace, spans = submitted[0]
    assert len(spans) == 1 and updates
    assert await _row_cost(trace) == Decimal("4")


# The calls of one run: both conventions, a cache, two models, and a failed
# attempt that reported usage before its retry answered.
_RUN: list[tuple[dict[str, Any], str, str | None]] = [
    ({"input_tokens": 900, "output_tokens": 40, "cache_read_input_tokens": 5_000}, "big", None),
    ({"input_tokens": 300, "output_tokens": 0}, "big", "stream aborted"),
    ({"input_tokens": 300, "output_tokens": 25, "cache_creation_input_tokens": 700}, "big", None),
    (
        {
            "prompt_tokens": 2_000,
            "completion_tokens": 90,
            "total_tokens": 2_090,
            "prompt_tokens_details": {"cached_tokens": 1_500},
            "completion_tokens_details": {"reasoning_tokens": 30},
        },
        "small",
        None,
    ),
]


@pytest.mark.asyncio
async def test_a_cut_run_reads_like_the_same_calls_ended_normally(submitted: list[Any]) -> None:
    loop_usage: dict[str, Any] = {}
    for calls_ended_normally in (False, True):
        ctx = _root()
        for usage, model, error in _RUN:
            _call(ctx, usage, model=model, error=error)
        if not calls_ended_normally:
            lft.end_trace(ctx, error="cancelled")
            continue
        for index, (usage, model, _) in enumerate(_RUN):
            # As the loop sums each call, the failed attempt once.
            loop_usage = (
                add_call_usage(loop_usage, usage, run_model="big", served_model=model) if index else dict(usage)
            )
        lft.end_trace(ctx, output="done", usage=loop_usage, model="big")
    (cut, cut_spans), (normal, normal_spans) = submitted
    assert (cut.input_tokens, cut.output_tokens, cut.total_tokens) == (
        normal.input_tokens,
        normal.output_tokens,
        normal.total_tokens,
    )
    assert await _row_cost(cut) == await _row_cost(normal) == await _span_cost(cut, cut_spans)
    assert await _span_cost(normal, normal_spans) == await _span_cost(cut, cut_spans)
    assert _cached_input_tokens(cut.usage_details) == _cached_input_tokens(normal.usage_details)
    assert COST_BASIS_KEY not in normal.metadata


@pytest.mark.asyncio
async def test_a_usage_handed_over_is_not_replaced_by_the_spans(submitted: list[Any]) -> None:
    ctx = _root()
    _call(ctx, {"input_tokens": 10, "output_tokens": 1})
    lft.end_trace(ctx, output="done", usage={"input_tokens": 1_000_000, "output_tokens": 0}, model="big")
    trace, _ = submitted[0]
    assert await _row_cost(trace) == Decimal("4")
    assert USAGE_PARTS_KEY not in trace.usage_details


@pytest.mark.asyncio
async def test_a_lost_background_run_costs_what_its_checkpointed_calls_cost(
    submitted: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    ctx = _root()
    _call(ctx, {"input_tokens": 1_000_000, "output_tokens": 0})
    lft.end_trace(ctx, error="x")
    _, spans = submitted.pop()

    async def _read(_task_id: Any) -> Any:
        return {"trace_id": str(uuid.uuid4()), "model": "big"}, spans

    monkeypatch.setattr(background_run, "read_checkpoint", _read)
    task = SimpleNamespace(id=uuid.uuid4(), metadata_json={}, user_id=None, target_agent_id=None)
    assert await background_run.close_lost_background_run(task, reason="lease expired") is not None
    trace, _ = submitted[0]
    assert await _row_cost(trace) == Decimal("4")
    # The call in flight was never checkpointed.
    assert trace.metadata[COST_BASIS_KEY]["lower_bound"] is True
