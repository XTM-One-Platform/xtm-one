"""The Anthropic Admin integration reads the organization's usage and cost (#6289).

Pins the path, the headers and the query of each read tool (by patching the
module's ``_get``), the cents-to-dollars formatting, the pagination cursor and
the registrations in ``PROVIDER_TOOLS``, the catalog and Test Connection.
"""

from __future__ import annotations

import pytest

from app.integrations.providers import anthropic_admin
from app.integrations.providers.anthropic_admin import build_anthropic_admin_headers, build_tools
from app.tools.base import CallableToolExecutor

_TOKEN = "sk-ant-admin01-test"


def _tools(token: str = _TOKEN) -> tuple[dict, list]:
    executor = CallableToolExecutor()
    definitions = build_tools(token, executor)
    return executor._handlers, definitions


def _patch(monkeypatch, data: dict | None = None, err: str | None = None) -> dict:
    captured: dict = {}

    async def _fake(api_key, path, action, params, *, beta=None):
        captured.update(api_key=api_key, path=path, params=params, beta=beta)
        return data, err

    monkeypatch.setattr(anthropic_admin, "_get", _fake)
    return captured


def _no_call(monkeypatch) -> None:
    async def _must_not(*args, **kwargs):
        raise AssertionError("_get must not be called")

    monkeypatch.setattr(anthropic_admin, "_get", _must_not)


def test_every_tool_is_a_read_of_the_admin_integration():
    _, definitions = _tools()
    assert {d.name for d in definitions} == {
        "get_anthropic_cost_report",
        "get_anthropic_cost_by_dimension",
        "get_anthropic_messages_usage",
        "get_anthropic_claude_code_usage",
    }
    assert all(d.read_only for d in definitions)
    assert {d.source for d in definitions} == {"integration:anthropic_admin"}


def test_headers_carry_the_key_version_and_beta():
    headers = build_anthropic_admin_headers("  sk-ant-admin01-x  ", beta="analytics-usage-cost-2026-08-24")
    assert headers["x-api-key"] == "sk-ant-admin01-x"
    assert headers["anthropic-version"]
    assert headers["anthropic-beta"] == "analytics-usage-cost-2026-08-24"
    assert "anthropic-beta" not in build_anthropic_admin_headers("k")


@pytest.mark.asyncio
async def test_cost_report_query_and_dollars(monkeypatch):
    captured = _patch(
        monkeypatch,
        {
            "data": [
                {
                    "starting_at": "2026-11-01T00:00:00Z",
                    "results": [
                        {"amount": "12345.6", "currency": "USD", "description": "Claude Opus Usage - Input Tokens"},
                        {"amount": "54.4", "currency": "USD", "description": "Web search"},
                    ],
                }
            ],
            "has_more": True,
            "next_page": "page_abc",
        },
    )
    handlers, _ = _tools()
    out = await handlers["get_anthropic_cost_report"](
        starting_at="2026-11-01T00:00:00Z", ending_at="2026-12-01T00:00:00Z", group_by=["description"], limit=99
    )
    assert captured["path"] == "/cost_report"
    params = captured["params"]
    assert ("starting_at", "2026-11-01T00:00:00Z") in params
    assert ("ending_at", "2026-12-01T00:00:00Z") in params
    assert ("group_by[]", "description") in params
    assert ("limit", 31) in params  # clamped to the API's maximum
    assert "$123.46" in out
    assert "total on this page $124.00" in out
    assert "page='page_abc'" in out


@pytest.mark.asyncio
async def test_cost_report_refuses_an_unknown_group(monkeypatch):
    _no_call(monkeypatch)
    handlers, _ = _tools()
    out = await handlers["get_anthropic_cost_report"](starting_at="2026-11-01T00:00:00Z", group_by="model")
    assert "unknown group_by" in out


@pytest.mark.asyncio
async def test_a_range_needs_its_start(monkeypatch):
    _no_call(monkeypatch)
    handlers, _ = _tools()
    for name in ("get_anthropic_cost_report", "get_anthropic_cost_by_dimension", "get_anthropic_messages_usage"):
        assert "'starting_at'" in await handlers[name]()


@pytest.mark.asyncio
async def test_cost_by_dimension_sends_the_beta_and_formats_rows(monkeypatch):
    captured = _patch(
        monkeypatch,
        {
            "data": [
                {
                    "cost": {"amount": "41280.0", "list_amount": "51600.0", "currency": "USD", "requests": 128},
                    "group": {"product": "claude_code", "actor": {"type": "user_actor", "email_address": "a@b.c"}},
                    "starting_at": "2026-11-01T00:00:00Z",
                    "ending_at": "2026-12-01T00:00:00Z",
                }
            ],
            "has_more": False,
            "next_page": None,
            "data_refreshed_at": "2026-12-01T06:00:00Z",
        },
    )
    handlers, _ = _tools()
    out = await handlers["get_anthropic_cost_by_dimension"](
        starting_at="2026-11-01T00:00:00Z",
        ending_at="2026-12-01T00:00:00Z",
        group_by=["product", "actor"],
        products="claude_code,chat",
    )
    assert captured["path"] == "/analytics/cost"
    assert captured["beta"] == "analytics-usage-cost-2026-08-24"
    assert ("products[]", "claude_code") in captured["params"]
    assert ("products[]", "chat") in captured["params"]
    assert ("group_by[]", "actor") in captured["params"]
    assert "product=claude_code" in out
    assert "actor=a@b.c" in out
    assert "$412.80" in out and "list $516.00" in out
    assert "128 request(s)" in out
    assert "More results" not in out


@pytest.mark.asyncio
async def test_cost_by_dimension_buckets_need_an_end(monkeypatch):
    _no_call(monkeypatch)
    handlers, _ = _tools()
    out = await handlers["get_anthropic_cost_by_dimension"](starting_at="2026-11-01T00:00:00Z", time_bucket_width="1d")
    assert "'ending_at' is required" in out


@pytest.mark.asyncio
async def test_messages_usage_sums_the_cache_writes(monkeypatch):
    captured = _patch(
        monkeypatch,
        {
            "data": [
                {
                    "starting_at": "2026-11-01T00:00:00Z",
                    "results": [
                        {
                            "model": "claude-opus-5-5",
                            "uncached_input_tokens": 100,
                            "cache_read_input_tokens": 20,
                            "cache_creation": {"ephemeral_5m_input_tokens": 3, "ephemeral_1h_input_tokens": 4},
                            "output_tokens": 50,
                            "server_tool_use": {"web_search_requests": 2},
                        }
                    ],
                }
            ],
            "has_more": False,
        },
    )
    handlers, _ = _tools()
    out = await handlers["get_anthropic_messages_usage"](
        starting_at="2026-11-01T00:00:00Z", group_by=["model"], models=["claude-opus-5-5"], bucket_width="1h", limit=500
    )
    assert captured["path"] == "/usage_report/messages"
    assert ("bucket_width", "1h") in captured["params"]
    assert ("limit", 168) in captured["params"]
    assert ("models[]", "claude-opus-5-5") in captured["params"]
    assert "model=claude-opus-5-5" in out
    assert "input 100, cache read 20, cache write 7, output 50, web searches 2" in out


@pytest.mark.asyncio
async def test_claude_code_usage_one_day_with_estimated_cost(monkeypatch):
    captured = _patch(
        monkeypatch,
        {
            "data": [
                {
                    "actor": {"type": "user_actor", "email_address": "dev@example.com"},
                    "core_metrics": {
                        "commits_by_claude_code": 8,
                        "lines_of_code": {"added": 342, "removed": 128},
                        "num_sessions": 15,
                        "pull_requests_by_claude_code": 2,
                    },
                    "customer_type": "subscription",
                    "subscription_type": "enterprise",
                    "date": "2026-11-03T00:00:00Z",
                    "model_breakdown": [
                        {"model": "claude-opus-5-5", "estimated_cost": {"amount": 186, "currency": "USD"}},
                        {"model": "claude-sonnet-5-5", "estimated_cost": {"amount": 42, "currency": "USD"}},
                    ],
                }
            ],
            "has_more": True,
            "next_page": "page_next",
        },
    )
    handlers, _ = _tools()
    out = await handlers["get_anthropic_claude_code_usage"](date="2026-11-03T10:00:00Z")
    assert captured["path"] == "/usage_report/claude_code"
    assert ("starting_at", "2026-11-03") in captured["params"]
    assert "dev@example.com (enterprise)" in out
    assert "15 session(s), +342/-128 lines, 8 commit(s), 2 PR(s)" in out
    assert "estimated $2.28" in out
    assert "page='page_next'" in out


@pytest.mark.asyncio
async def test_claude_code_usage_needs_a_day(monkeypatch):
    _no_call(monkeypatch)
    handlers, _ = _tools()
    assert "'date'" in await handlers["get_anthropic_claude_code_usage"](date="")


@pytest.mark.asyncio
async def test_an_api_error_is_returned_as_is(monkeypatch):
    _patch(monkeypatch, err="Error: Anthropic Admin returned HTTP 401")
    handlers, _ = _tools()
    out = await handlers["get_anthropic_cost_report"](starting_at="2026-11-01T00:00:00Z")
    assert out == "Error: Anthropic Admin returned HTTP 401"


@pytest.mark.asyncio
async def test_a_missing_key_short_circuits():
    handlers, _ = _tools(token="")
    out = await handlers["get_anthropic_cost_report"](starting_at="2026-11-01T00:00:00Z")
    assert "api key is missing" in out.lower()


def test_rows_past_the_cap_are_counted_and_named():
    """Review on #6290: rows past the cap count in the total and the note names them."""
    cap = anthropic_admin._MAX_ROWS
    rows = [
        {
            "starting_at": "2026-11-01T00:00:00Z",
            "ending_at": "2026-11-02T00:00:00Z",
            "group": {},
            "cost": {"amount": "100"},
        }
        for _ in range(cap + 5)
    ]
    out = anthropic_admin.format_analytics_cost({"data": rows}, [])
    assert f"{cap + 5} row(s), total on this page ${cap + 5}.00" in out
    assert "5 more row(s) not shown, counted in the total" in out
    assert out.count("\n- ") == cap

    records = [
        {
            "date": "2026-11-01",
            "actor": {"email_address": f"u{i}@x"},
            "core_metrics": {},
            "model_breakdown": [{"model": "m", "estimated_cost": {"amount": "100"}}],
        }
        for i in range(cap + 3)
    ]
    out = anthropic_admin.format_claude_code_usage({"data": records})
    assert f"{cap + 3} record(s), estimated total on this page ${cap + 3}.00" in out
    assert "3 more row(s) not shown, counted in the total" in out
    assert out.count("\n- ") == cap


def test_registered_in_the_builders_and_the_catalog():
    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.services.integration_tools import PROVIDER_TOOLS

    assert PROVIDER_TOOLS["anthropic_admin"] is build_tools
    entry = PROVIDER_CATALOG["anthropic_admin"]
    assert entry["integration_category"] == "ai_models"
    assert entry["fields"] == ["api_key"]
    assert "seat fees" in entry["setup_guide"]["notes"]
