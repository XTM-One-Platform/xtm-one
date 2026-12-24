"""The Module Analyst ceiling ledger on PostgreSQL (#101 S14b, dev-docs/platform-health.md 12.5):
test (i) a forced over-spend is refused at the day and month ceiling, a booking replaces the
reservation, and the ledger is apart from the analysis ledger."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from app.llm.base import ChatMessage, ChatResponse
from app.models.health_analysis import HealthAnalysisSpend, HealthModuleAnalystSpend
from app.services.health import module_analyst_budget as mab
from app.services.health import module_analyst_ceiling as mac
from app.services.health.settings import HealthModuleAnalystSettings
from app.services.tracing.cost_calculator import ModelPrice
from tests.test_provisioning_postgres import _temp_database

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 21, 3, 0, tzinfo=UTC)


def _settings(**kw) -> HealthModuleAnalystSettings:
    values = {
        "cycle_tokens": 100_000,
        "day_tokens": 10_000,
        "day_cost_usd": Decimal("1"),
        "month_tokens": 100_000,
        "month_cost_usd": Decimal("10"),
    }
    values.update(kw)
    return HealthModuleAnalystSettings(**values)


async def test_a_forced_over_spend_is_refused_at_the_day_ceiling():
    async with _temp_database("ma_day") as sessions, sessions() as db:
        assert await mab.reserve(db, _settings(), now=T0, tokens=8_000, cost=Decimal("0.5")) is None
        await db.commit()
        refusal = await mab.reserve(db, _settings(), now=T0, tokens=3_000, cost=Decimal("0.1"))
        assert refusal == mab.REFUSED_CEILING_REACHED
        day = await db.get(HealthModuleAnalystSpend, mab.day_period(T0))
        assert day.reserved_tokens == 8_000


async def test_a_forced_over_spend_is_refused_at_the_month_ceiling():
    async with _temp_database("ma_month") as sessions, sessions() as db:
        settings = _settings(day_tokens=1_000_000, day_cost_usd=Decimal("100"), month_cost_usd=Decimal("1"))
        assert await mab.reserve(db, settings, now=T0, tokens=100, cost=Decimal("0.9")) is None
        assert await mab.reserve(db, settings, now=T0, tokens=100, cost=Decimal("0.2")) == mab.REFUSED_CEILING_REACHED


async def test_a_booking_replaces_the_reservation_with_the_real_usage():
    async with _temp_database("ma_book") as sessions, sessions() as db:
        assert await mab.reserve(db, _settings(), now=T0, tokens=5_000, cost=Decimal("0.5")) is None
        await mab.book(
            db,
            now=T0,
            reserved_tokens=5_000,
            reserved_cost=Decimal("0.5"),
            spent_tokens=1_200,
            spent_cost=Decimal("0.1"),
        )
        await db.commit()
        for period in (mab.day_period(T0), mab.month_period(T0)):
            row = await db.get(HealthModuleAnalystSpend, period)
            assert (row.reserved_tokens, row.spent_tokens) == (0, 1_200)
            assert Decimal(row.spent_cost_usd) == Decimal("0.1")
        assert (await mab.spend(db, T0))["day"]["tokens"] == 1_200
        # One ceiling, one ledger: the analysis ledger did not move.
        assert await db.scalar(select(func.count()).select_from(HealthAnalysisSpend)) == 0


#: The largest full round measured for each checker (dev-docs 13.7), in tokens with the cache.
_LARGEST_ROUNDS = {"opencti": 368_995, "openaev": 373_665, "opencrq": 228_753}
_CALLS = 8
_PRICE = ModelPrice(
    provider="anthropic",
    model_id="m",
    model_pattern=None,
    input_price_per_1m=Decimal(5),
    output_price_per_1m=Decimal(25),
    cache_read_price_per_1m=Decimal("0.5"),
    cache_write_price_per_1m=Decimal("6.25"),
    effective_from=date(2026, 1, 1),
    is_custom=False,
)


class _CachedRound:
    """A provider whose calls add up to one measured round, nearly all of it read from the cache."""

    default_model = "m"

    def __init__(self, tokens: int) -> None:
        self._left = tokens
        self._per_call = tokens // _CALLS
        self.calls = 0

    async def chat_stream_with_tools(self, messages: Any, tools: Any = None, **kwargs: Any) -> ChatResponse:
        self.calls += 1
        tokens = self._left if self.calls == _CALLS else self._per_call
        self._left -= tokens
        usage = {
            "input_tokens": 10,
            "output_tokens": 500,
            "cache_creation_input_tokens": 4_000,
            "cache_read_input_tokens": tokens - 4_510,
        }
        return ChatResponse(content="ok", model="m", usage=usage)


async def test_a_day_of_the_largest_measured_rounds_fits_the_default_ceilings() -> None:
    """#6576: the cache counts on the cycle, day and month tokens, and no healthy round is stopped."""
    # The last call of a round still reserves its worst case: just under 80,000 tokens.
    messages = [ChatMessage(role="user", content="x" * 143_000)]

    async def _price(db: Any, model: str) -> ModelPrice:
        return _PRICE

    async def _defaults(db: Any) -> HealthModuleAnalystSettings:
        return HealthModuleAnalystSettings()

    async with _temp_database("ma_round") as sessions:
        for tokens in _LARGEST_ROUNDS.values():
            inner = _CachedRound(tokens)
            llm = mac.ModuleAnalystCeilingLLM(
                inner,
                model="m",
                session_factory=sessions,
                price_resolver=_price,
                settings_loader=_defaults,
                clock=lambda: T0,
            )
            for _ in range(_CALLS):
                await llm.chat_stream_with_tools(messages, None, max_tokens=64_000)
            assert (llm.refusal, inner.calls) == (None, _CALLS)
            assert llm.cycle_tokens_used == tokens
        async with sessions() as db:
            spent = await mab.spend(db, T0)
        assert spent["day"]["tokens"] == spent["month"]["tokens"] == sum(_LARGEST_ROUNDS.values())
