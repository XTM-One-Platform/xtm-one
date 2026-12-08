"""Platform Health analysis model resolution (#4376): an empty routing model is optional.

The analysis runs on the routing model when one is set, else the fallback model, else the
router's default tiers (agent default model, platform default, any configured provider), the
way a routing-source agent falls through (``app/llm/agent_model.py``). ``no_model`` only when
nothing resolves; ``no_price`` names the model it resolved. No database: ``analyse_module`` is
driven with a fake session and an ``llm_factory`` double.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.health import analysis
from app.services.health.settings import HealthAnalysisSettings

NOW = datetime(2026, 12, 8, 21, 0, tzinfo=UTC)


def _settings() -> HealthAnalysisSettings:
    return HealthAnalysisSettings(
        enabled=True,
        day_tokens=100_000,
        day_cost_usd=Decimal("10"),
        month_tokens=1_000_000,
        month_cost_usd=Decimal("100"),
    )


class _DB:
    """The few session calls ``analyse_module`` makes, recorded in memory."""

    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}

    async def get(self, model, key):
        return self.rows.get(key)

    def add(self, row) -> None:
        self.rows[row.module] = row

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class _LLM:
    provider_name = "fake"

    def __init__(self) -> None:
        self.models: list[str | None] = []

    async def chat(self, messages, model=None, temperature=0.7, max_tokens=4096, **kwargs):
        self.models.append(model)
        return SimpleNamespace(content="One fix.", usage={"input_tokens": 300, "output_tokens": 50})


@pytest.fixture
def wired(monkeypatch):
    """Two open findings, no tracing backend, no ledger, a price for every model but 'unpriced'."""
    import app.llm.attribution as attribution
    import app.services.langfuse_tracing as tracing
    import app.services.tracing.cost_calculator as cost

    async def open_findings(db, module):
        return [
            SimpleNamespace(
                id=f"f{i}",
                module=module,
                severity="critical",
                check_id="opencti.connectors",
                category="availability",
                subject={"registration_id": "r1"},
                evidence={"values": {"down": 1}},
                recommendation="Restart it",
            )
            for i in range(2)
        ]

    async def trace_llm_call(db, **kwargs):
        return None

    async def price_any(db, model):
        return None if model == "unpriced" else SimpleNamespace(name=model)

    def price_usage(usage, price):
        if price is None:
            return None
        tokens = sum(int(v) for k, v in (usage or {}).items() if k in ("input_tokens", "output_tokens"))
        return SimpleNamespace(total_cost=Decimal(tokens) / Decimal(1000))

    async def no_ledger(*args, **kwargs):
        return None

    monkeypatch.setattr(analysis, "open_findings", open_findings)
    monkeypatch.setattr(analysis, "finding_is_stale", lambda row, now: False)
    monkeypatch.setattr(analysis, "reserve", no_ledger)
    monkeypatch.setattr(analysis, "book", no_ledger)
    monkeypatch.setattr(tracing, "trace_llm_call", trace_llm_call)
    monkeypatch.setattr(tracing, "end_trace", lambda *a, **k: None)
    monkeypatch.setattr(attribution, "provider_config_metadata", lambda llm: {})
    monkeypatch.setattr(cost, "resolve_model_price_any", price_any)
    monkeypatch.setattr(cost, "price_usage", price_usage)


async def _run(llm_factory) -> tuple[analysis.AnalysisOutcome, Any]:
    db = _DB()
    outcome = await analysis.analyse_module(
        db, "opencti", _settings(), now=NOW, trigger="on_demand", llm_factory=llm_factory
    )
    return outcome, db.rows.get("opencti")


@pytest.mark.asyncio
async def test_no_routing_model_and_a_priced_default_model_completes(wired):
    llm = _LLM()

    async def default_model(db):
        return llm, "default-model"

    outcome, row = await _run(default_model)
    assert outcome.status == "completed"
    assert (row.status, row.model, row.summary) == ("completed", "default-model", "One fix.")
    assert llm.models == ["default-model"]


@pytest.mark.asyncio
async def test_no_model_at_all_is_refused_no_model(wired):
    async def nothing(db):
        return None

    outcome, row = await _run(nothing)
    assert (outcome.status, outcome.reason) == ("refused", "no_model")
    assert (row.status, row.reason, row.model) == ("refused", "no_model", None)


@pytest.mark.asyncio
async def test_a_routing_model_set_is_the_one_used(wired):
    llm = _LLM()

    async def routing(db):
        return llm, "routing-model"

    outcome, row = await _run(routing)
    assert outcome.status == "completed"
    assert row.model == "routing-model" and llm.models == ["routing-model"]


@pytest.mark.asyncio
async def test_a_resolved_model_without_a_price_is_refused_and_named(wired):
    llm = _LLM()

    async def unpriced(db):
        return llm, "unpriced"

    outcome, row = await _run(unpriced)
    assert (outcome.status, outcome.reason) == ("refused", "no_price")
    assert (row.reason, row.model) == ("no_price", "unpriced")
    assert llm.models == []


def _platform(monkeypatch, *, routing=None, routing_pid=None, fallback=None, fallback_pid=None):
    """Stub the platform settings and record the router calls of ``resolve_analysis_model``."""
    import app.api.v1.platform_settings_helpers as helpers
    import app.llm.router as router

    ps = SimpleNamespace(
        routing_model=routing,
        routing_provider_id=routing_pid,
        fallback_model=fallback,
        fallback_provider_id=fallback_pid,
    )

    async def get_platform_settings(db):
        return ps

    calls: list[dict[str, Any]] = []

    async def get_llm_for_user(db, user_id, provider_override=None, model_override=None, **kwargs):
        calls.append({"user_id": user_id, "model_override": model_override, **kwargs})
        return SimpleNamespace(default_model="provider-default"), model_override or "agent-default"

    monkeypatch.setattr(helpers, "get_platform_settings", get_platform_settings)
    monkeypatch.setattr(router, "get_llm_for_user", get_llm_for_user)
    return calls


@pytest.mark.asyncio
async def test_the_default_resolver_falls_through_to_the_tiers_when_routing_is_empty(monkeypatch):
    calls = _platform(monkeypatch)
    resolved = await analysis.resolve_analysis_model(None)
    assert resolved is not None and resolved[1] == "agent-default"
    assert calls == [{"user_id": None, "model_override": None}]


@pytest.mark.asyncio
async def test_the_default_resolver_keeps_the_routing_model_and_its_provider(monkeypatch):
    calls = _platform(monkeypatch, routing="light", routing_pid="p1", fallback="fb")
    resolved = await analysis.resolve_analysis_model(None)
    assert resolved is not None and resolved[1] == "light"
    assert calls == [{"user_id": None, "model_override": "light", "provider_id_override": "p1"}]


@pytest.mark.asyncio
async def test_the_default_resolver_tries_the_fallback_model_before_the_tiers(monkeypatch):
    calls = _platform(monkeypatch, fallback="fb", fallback_pid="p2")
    resolved = await analysis.resolve_analysis_model(None)
    assert resolved is not None and resolved[1] == "fb"
    assert calls == [{"user_id": None, "model_override": "fb", "provider_id_override": "p2"}]


@pytest.mark.asyncio
async def test_the_default_resolver_answers_none_when_the_router_refuses(monkeypatch):
    import app.llm.router as router

    _platform(monkeypatch)

    async def refuse(db, user_id, **kwargs):
        raise RuntimeError("no provider is configured")

    monkeypatch.setattr(router, "get_llm_for_user", refuse)
    assert await analysis.resolve_analysis_model(None) is None
