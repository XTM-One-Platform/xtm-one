# SPDX-License-Identifier: Apache-2.0

"""Anthropic Admin integration: the organization's Claude usage and cost, read only.

Reads the Usage and Cost endpoints of the Anthropic Admin API with an Admin API
key (``sk-ant-admin...``), so an agent can report what the organization spends on
Claude: the Claude API, Claude Code and the claude.ai products (Claude for
Enterprise / Team usage). Every tool is a read; nothing is ever written.

Distinct from the ``anthropic`` integration, which queries Claude models with a
regular API key: an Admin API key cannot call the Messages API and a regular key
cannot read the organization's reports.

Not covered: the per-seat subscription fees of Claude for Enterprise and Team.
The Admin API exposes no endpoint for them; the cost endpoints carry usage cost.

API docs: https://platform.claude.com/docs/en/api/admin-api
Auth: the Admin API key in the ``x-api-key`` header, plus ``anthropic-version``.
Base URL: https://api.anthropic.com/v1/organizations
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from app.core.egress import egress_client
from app.integrations.http import TRANSIENT_RETRY_STATUSES, safe_request
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

_PROVIDER = "Anthropic Admin"
_SOURCE = "integration:anthropic_admin"
ANTHROPIC_ADMIN_API = "https://api.anthropic.com/v1/organizations"
_API_VERSION = "2023-06-01"
# The Usage and Cost Analytics endpoints (``/analytics/...``) are in beta.
_ANALYTICS_BETA = "analytics-usage-cost-2026-08-24"
_TIMEOUT = 60
# Rows written into one tool result; the rest stays behind ``next_page``.
_MAX_ROWS = 200

_COST_GROUPS = ("description", "workspace_id")
_USAGE_GROUPS = (
    "account_id",
    "api_key_id",
    "context_window",
    "inference_geo",
    "model",
    "service_account_id",
    "service_tier",
    "speed",
    "workspace_id",
)
_ANALYTICS_GROUPS = (
    "actor",
    "actor_type",
    "api_key_id",
    "context_window",
    "cost_type",
    "inference_geo",
    "model",
    "product",
    "service_tier",
    "speed",
    "token_type",
    "workspace_id",
)
_BUCKET_LIMITS = {"1d": 31, "1h": 168, "1m": 1440}


def build_anthropic_admin_headers(api_key: str, *, beta: str | None = None) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    headers = {
        "x-api-key": (api_key or "").strip(),
        "anthropic-version": _API_VERSION,
        "Accept": "application/json",
    }
    if beta:
        headers["anthropic-beta"] = beta
    return headers


def _str_list(value: Any) -> list[str]:
    """An LLM-supplied list or comma-separated string, cleaned and deduplicated."""
    if isinstance(value, str):
        items: list[Any] = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return []
    out: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _groups(value: Any, allowed: tuple[str, ...]) -> tuple[list[str], str | None]:
    groups = _str_list(value)
    unknown = [g for g in groups if g not in allowed]
    if unknown:
        return [], f"Error: unknown group_by value(s) {', '.join(unknown)}; allowed: {', '.join(allowed)}."
    return groups, None


def _limit(value: Any, default: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(hi, n))


def _cents_to_usd(amount: Any) -> str:
    """An amount in cents as a decimal string (the API's unit) to dollars."""
    try:
        return f"{(Decimal(str(amount)) / 100):.2f}"
    except (InvalidOperation, ValueError):
        return "?"


def _decimal(amount: Any) -> Decimal:
    """An API amount as a Decimal; an unreadable one counts as zero in a total."""
    try:
        return Decimal(str(amount or 0))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _label(row: dict[str, Any], keys: tuple[str, ...]) -> str:
    parts = [f"{k}={row[k]}" for k in keys if row.get(k) not in (None, "")]
    return ", ".join(parts) if parts else "all"


def _actor_label(actor: Any) -> str:
    if not isinstance(actor, dict):
        return ""
    return str(
        actor.get("email_address")
        or actor.get("api_key_name")
        or actor.get("user_id")
        or actor.get("service_account_id")
        or actor.get("api_key_id")
        or actor.get("type")
        or ""
    )


def _more_rows(rows: int) -> str:
    """The note naming the rows counted in the totals but not written out."""
    if rows <= _MAX_ROWS:
        return ""
    return f"\n({rows - _MAX_ROWS} more row(s) not shown, counted in the total: narrow the range or lower 'limit'.)"


def _page_footer(data: dict[str, Any]) -> str:
    if data.get("has_more") and data.get("next_page"):
        return f"\nMore results: call again with page='{data['next_page']}'."
    return ""


async def _get(
    api_key: str, path: str, action: str, params: list[tuple[str, Any]], *, beta: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """GET an Admin API path: ``(data, None)`` or ``(None, error worded for the model)``."""
    if not (api_key or "").strip():
        return None, f"Error: {_PROVIDER} API key is missing. Configure the integration."
    async with egress_client(timeout=_TIMEOUT) as client:
        resp, err = await safe_request(
            client,
            "get",
            f"{ANTHROPIC_ADMIN_API}{path}",
            _PROVIDER,
            action,
            headers=build_anthropic_admin_headers(api_key, beta=beta),
            params=[(k, v) for k, v in params if v not in (None, "")],
            retry_statuses=TRANSIENT_RETRY_STATUSES,  # every call is a read
        )
    if err:
        return None, err
    try:
        data = resp.json()
    except ValueError:
        return None, f"Error: {_PROVIDER} returned a non-JSON response while trying to {action}."
    return (data if isinstance(data, dict) else {}), None


def _range_params(starting_at: str, ending_at: str) -> tuple[list[tuple[str, Any]], str | None]:
    start = (starting_at or "").strip()
    if not start:
        return [], "Error: 'starting_at' (an RFC 3339 timestamp, e.g. 2026-11-01T00:00:00Z) is required."
    return [("starting_at", start), ("ending_at", (ending_at or "").strip())], None


def format_cost_report(data: dict[str, Any], groups: list[str]) -> str:
    """Daily cost buckets: one line per bucket and group, in USD, with a total."""
    lines: list[str] = []
    total = Decimal(0)
    rows = 0
    for bucket in data.get("data") or []:
        day = str(bucket.get("starting_at") or "")[:10]
        for item in bucket.get("results") or []:
            total += _decimal(item.get("amount"))
            rows += 1
            if rows <= _MAX_ROWS:
                label = _label(item, tuple(groups)) if groups else "all"
                lines.append(f"- {day} {label}: ${_cents_to_usd(item.get('amount'))}")
    if not lines:
        return "No cost in this range." + _page_footer(data)
    head = f"Anthropic cost (USD), {rows} row(s), total on this page ${_cents_to_usd(total)}:"
    more = f"\n({rows - _MAX_ROWS} more row(s) not shown: narrow the range.)" if rows > _MAX_ROWS else ""
    return head + "\n" + "\n".join(lines) + more + _page_footer(data)


def format_messages_usage(data: dict[str, Any], groups: list[str]) -> str:
    """Token usage buckets: input (uncached, cache read, cache write), output, web searches."""
    lines: list[str] = []
    rows = 0
    for bucket in data.get("data") or []:
        start = str(bucket.get("starting_at") or "")
        for item in bucket.get("results") or []:
            rows += 1
            if rows > _MAX_ROWS:
                continue
            cache = item.get("cache_creation") or {}
            cache_write = int(cache.get("ephemeral_5m_input_tokens") or 0) + int(
                cache.get("ephemeral_1h_input_tokens") or 0
            )
            searches = (item.get("server_tool_use") or {}).get("web_search_requests") or 0
            label = _label(item, tuple(groups)) if groups else "all"
            lines.append(
                f"- {start} {label}: input {item.get('uncached_input_tokens') or 0}, "
                f"cache read {item.get('cache_read_input_tokens') or 0}, cache write {cache_write}, "
                f"output {item.get('output_tokens') or 0}, web searches {searches}"
            )
    if not lines:
        return "No Messages API usage in this range." + _page_footer(data)
    more = f"\n({rows - _MAX_ROWS} more row(s) not shown: narrow the range.)" if rows > _MAX_ROWS else ""
    return f"Anthropic Messages API usage (tokens), {rows} row(s):\n" + "\n".join(lines) + more + _page_footer(data)


def format_claude_code_usage(data: dict[str, Any]) -> str:
    """Claude Code records: one line per actor and day, with the estimated cost by model."""
    lines: list[str] = []
    total = Decimal(0)
    records = data.get("data") or []
    for index, record in enumerate(records):
        metrics = record.get("core_metrics") or {}
        loc = metrics.get("lines_of_code") or {}
        cost = Decimal(0)
        models: list[str] = []
        for entry in record.get("model_breakdown") or []:
            cost += _decimal((entry.get("estimated_cost") or {}).get("amount"))
            models.append(str(entry.get("model") or "?"))
        total += cost
        if index >= _MAX_ROWS:
            continue
        kind = record.get("subscription_type") or record.get("customer_type") or ""
        lines.append(
            f"- {str(record.get('date') or '')[:10]} {_actor_label(record.get('actor')) or '?'}"
            f"{' (' + str(kind) + ')' if kind else ''}: {metrics.get('num_sessions') or 0} session(s), "
            f"+{loc.get('added') or 0}/-{loc.get('removed') or 0} lines, "
            f"{metrics.get('commits_by_claude_code') or 0} commit(s), "
            f"{metrics.get('pull_requests_by_claude_code') or 0} PR(s), "
            f"estimated ${_cents_to_usd(cost)} ({', '.join(models) or 'no model'})"
        )
    if not lines:
        return "No Claude Code usage on this day." + _page_footer(data)
    return (
        f"Claude Code usage, {len(records)} record(s), estimated total on this page ${_cents_to_usd(total)}:\n"
        + "\n".join(lines)
        + _more_rows(len(records))
        + _page_footer(data)
    )


def format_analytics_cost(data: dict[str, Any], groups: list[str]) -> str:
    """Cost-by-dimension rows: net amount (after discounts, before credits) and list price."""
    lines: list[str] = []
    total = Decimal(0)
    rows = data.get("data") or []
    for index, row in enumerate(rows):
        cost = row.get("cost") or {}
        total += _decimal(cost.get("amount"))
        if index >= _MAX_ROWS:
            continue
        group = dict(row.get("group") or {})
        if "actor" in group:
            group["actor"] = _actor_label(group.get("actor")) or None
        label = _label(group, tuple(groups)) if groups else "all"
        period = f"{str(row.get('starting_at') or '')[:16]} to {str(row.get('ending_at') or '')[:16]}"
        requests = cost.get("requests")
        lines.append(
            f"- {period} {label}: ${_cents_to_usd(cost.get('amount'))} "
            f"(list ${_cents_to_usd(cost.get('list_amount'))}"
            f"{', ' + str(requests) + ' request(s)' if requests is not None else ''})"
        )
    if not lines:
        return "No cost in this range." + _page_footer(data)
    refreshed = data.get("data_refreshed_at")
    return (
        f"Anthropic cost by dimension (USD), {len(rows)} row(s), total on this page ${_cents_to_usd(total)}"
        f"{', data as of ' + str(refreshed) if refreshed else ''}:\n"
        + "\n".join(lines)
        + _more_rows(len(rows))
        + _page_footer(data)
    )


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    api_key = (token or "").strip()

    async def get_anthropic_cost_report(
        starting_at: str = "",
        ending_at: str = "",
        group_by: list[str] | str | None = None,
        limit: int = 31,
        page: str = "",
    ) -> str:
        params, err = _range_params(starting_at, ending_at)
        if err:
            return err
        groups, err = _groups(group_by, _COST_GROUPS)
        if err:
            return err
        params += [("bucket_width", "1d"), ("limit", _limit(limit, 31, 31)), ("page", (page or "").strip())]
        params += [("group_by[]", g) for g in groups]
        data, err = await _get(api_key, "/cost_report", "read the cost report", params)
        if err:
            return err
        return format_cost_report(data or {}, groups)

    async def get_anthropic_cost_by_dimension(
        starting_at: str = "",
        ending_at: str = "",
        group_by: list[str] | str | None = None,
        products: list[str] | str | None = None,
        time_bucket_width: str = "",
        limit: int = 100,
        page: str = "",
    ) -> str:
        params, err = _range_params(starting_at, ending_at)
        if err:
            return err
        groups, err = _groups(group_by, _ANALYTICS_GROUPS)
        if err:
            return err
        width = (time_bucket_width or "").strip()
        if width and width not in _BUCKET_LIMITS:
            return "Error: 'time_bucket_width' is one of 1d, 1h, 1m."
        if width and not (ending_at or "").strip():
            return "Error: 'ending_at' is required with 'time_bucket_width'."
        params += [("time_bucket_width", width), ("limit", _limit(limit, 100, 1000)), ("page", (page or "").strip())]
        params += [("group_by[]", g) for g in groups]
        params += [("products[]", p) for p in _str_list(products)]
        data, err = await _get(api_key, "/analytics/cost", "read the cost by dimension", params, beta=_ANALYTICS_BETA)
        if err:
            return err
        return format_analytics_cost(data or {}, groups)

    async def get_anthropic_messages_usage(
        starting_at: str = "",
        ending_at: str = "",
        bucket_width: str = "1d",
        group_by: list[str] | str | None = None,
        models: list[str] | str | None = None,
        limit: int = 0,
        page: str = "",
    ) -> str:
        params, err = _range_params(starting_at, ending_at)
        if err:
            return err
        width = (bucket_width or "1d").strip()
        if width not in _BUCKET_LIMITS:
            return "Error: 'bucket_width' is one of 1d, 1h, 1m."
        groups, err = _groups(group_by, _USAGE_GROUPS)
        if err:
            return err
        params += [("bucket_width", width), ("page", (page or "").strip())]
        if limit:
            params.append(("limit", _limit(limit, _BUCKET_LIMITS[width], _BUCKET_LIMITS[width])))
        params += [("group_by[]", g) for g in groups]
        params += [("models[]", m) for m in _str_list(models)]
        data, err = await _get(api_key, "/usage_report/messages", "read the Messages API usage", params)
        if err:
            return err
        return format_messages_usage(data or {}, groups)

    async def get_anthropic_claude_code_usage(date: str = "", limit: int = 100, page: str = "") -> str:
        day = (date or "").strip()[:10]
        if len(day) != 10:
            return "Error: 'date' (one UTC day, YYYY-MM-DD) is required."
        params: list[tuple[str, Any]] = [
            ("starting_at", day),
            ("limit", _limit(limit, 100, 1000)),
            ("page", (page or "").strip()),
        ]
        data, err = await _get(api_key, "/usage_report/claude_code", "read the Claude Code usage", params)
        if err:
            return err
        return format_claude_code_usage(data or {})

    executor.register("get_anthropic_cost_report", get_anthropic_cost_report)
    executor.register("get_anthropic_cost_by_dimension", get_anthropic_cost_by_dimension)
    executor.register("get_anthropic_messages_usage", get_anthropic_messages_usage)
    executor.register("get_anthropic_claude_code_usage", get_anthropic_claude_code_usage)

    range_props = {
        "starting_at": {"type": "string", "description": "Start, RFC 3339 (e.g. 2026-11-01T00:00:00Z), inclusive."},
        "ending_at": {"type": "string", "description": "End, RFC 3339, exclusive (optional)."},
        "page": {"type": "string", "description": "The next_page cursor of the previous call."},
    }
    return [
        ToolDefinition(
            name="get_anthropic_cost_report",
            effects=Effects.READ,
            description=(
                "Read the Anthropic organization's daily cost in USD (Claude API, Claude Code and "
                "claude.ai usage; not seat fees), optionally by description (model and token type) "
                "or workspace, with the page total."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **range_props,
                    "group_by": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(_COST_GROUPS)},
                        "description": "Break the cost out by these fields.",
                    },
                    "limit": {"type": "integer", "description": "Days per page (1-31, default 31)."},
                },
                "required": ["starting_at"],
            },
            source=_SOURCE,
            read_only=True,
        ),
        ToolDefinition(
            name="get_anthropic_cost_by_dimension",
            effects=Effects.READ,
            description=(
                "Read the Anthropic organization's cost in USD by product (claude_code, chat, "
                "messages_api...), model, actor, cost type or workspace over at most 31 days, "
                "optionally per time bucket."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **range_props,
                    "group_by": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(_ANALYTICS_GROUPS)},
                        "description": "Dimensions to break the cost out by (at most 5).",
                    },
                    "products": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Only these products, e.g. claude_code, chat, messages_api.",
                    },
                    "time_bucket_width": {
                        "type": "string",
                        "enum": ["1d", "1h", "1m"],
                        "description": "One row per bucket; needs ending_at.",
                    },
                    "limit": {"type": "integer", "description": "Rows per page (1-1000, default 100)."},
                },
                "required": ["starting_at"],
            },
            source=_SOURCE,
            read_only=True,
        ),
        ToolDefinition(
            name="get_anthropic_messages_usage",
            effects=Effects.READ,
            description=(
                "Read the Anthropic organization's Messages API token usage per time bucket, "
                "optionally by model, workspace, API key or account."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    **range_props,
                    "bucket_width": {"type": "string", "enum": ["1d", "1h", "1m"], "description": "Default 1d."},
                    "group_by": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(_USAGE_GROUPS)},
                        "description": "Break the usage out by these fields.",
                    },
                    "models": {"type": "array", "items": {"type": "string"}, "description": "Only these models."},
                    "limit": {"type": "integer", "description": "Buckets per page (1d: 31, 1h: 168, 1m: 1440)."},
                },
                "required": ["starting_at"],
            },
            source=_SOURCE,
            read_only=True,
        ),
        ToolDefinition(
            name="get_anthropic_claude_code_usage",
            effects=Effects.READ,
            description=(
                "Read one UTC day of Claude Code usage per user or API key: sessions, lines, "
                "commits, pull requests and the estimated cost by model."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "The UTC day, YYYY-MM-DD."},
                    "limit": {"type": "integer", "description": "Records per page (1-1000, default 100)."},
                    "page": {"type": "string", "description": "The next_page cursor of the previous call."},
                },
                "required": ["date"],
            },
            source=_SOURCE,
            read_only=True,
        ),
    ]
