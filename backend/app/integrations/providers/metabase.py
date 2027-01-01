# SPDX-License-Identifier: Apache-2.0

"""Metabase integration: each person reads and builds with their own Metabase rights.

The integration holds the instance URL and its JWT signing secret, never a key
of its own. A call signs a short-lived JWT for the person signed in, exchanges
it for a Metabase session (``POST /auth/sso/to_session``) and runs with that
session, so Metabase applies that person's permissions.

A session is opened only for a person authenticated on the current request or
chat turn (:mod:`app.core.present_person`). A run made in somebody's name
without them (public widget, webhook, schedule) gets a refusal, never the
rights of the agent's owner.

Query language is MBQL: the tools build structured questions, not SQL.
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
import re
import time
import types
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any, Union, get_args, get_origin, get_type_hints

import jwt
from sqlalchemy import select

from app.core.database import async_session
from app.core.egress import egress_client
from app.core.present_person import present_person_id
from app.integrations.http import parse_compound_token, safe_request
from app.models.user import User
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects, ToolEffects

logger = logging.getLogger(__name__)

_PROVIDER = "Metabase"
_TIMEOUT = 120
#: Lifetime of the signed assertion; Metabase refuses one older than 180 s.
_JWT_LIFETIME_SECONDS = 60


class MetabaseError(Exception):
    """A refusal or failure, worded for the person asking."""


class _Session:
    """Calls to one Metabase instance with one person's session."""

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url
        self._headers = {"X-Metabase-Session": token}

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        async with egress_client(timeout=_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                method,
                f"{self.base_url}/api{path}",
                _PROVIDER,
                f"{method} {path}",
                headers=self._headers,
                **kwargs,
            )
        if err or resp is None:
            raise MetabaseError(err or f"Metabase did not answer {path}")
        return resp.json() if resp.content else {}


_session: ContextVar[_Session] = ContextVar("metabase_session")


class _Api:
    """The session of the tool call in progress."""

    @property
    def base_url(self) -> str:
        return _session.get().base_url

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return await _session.get().request("get", path, params=params)

    async def post(self, path: str, body: dict[str, Any]) -> Any:
        return await _session.get().request("post", path, json=body)

    async def put(self, path: str, body: dict[str, Any]) -> Any:
        return await _session.get().request("put", path, json=body)


api = _Api()


async def _present_email(person_id: str, *, allow_local_accounts: bool) -> str:
    """The email of the run's person, refused unless they are the one signed in."""
    present = present_person_id()
    if present is None or present != person_id:
        raise MetabaseError(
            "Metabase is only available to a person signed in to XTM One, with their own rights. "
            "This run has no such person (public, scheduled or triggered run)."
        )
    async with async_session() as db:
        result = await db.execute(
            select(User.email, User.is_active, User.sso_provider).where(User.id == uuid.UUID(present))
        )
        row = result.one_or_none()
    if row is None or not row.is_active:
        raise MetabaseError("Your XTM One account is not active.")
    if not row.sso_provider and not allow_local_accounts:
        raise MetabaseError(
            "Metabase requires an XTM One account signed in through SSO, because the email of another account "
            "is not verified."
        )
    return str(row.email)


async def _open_session(base_url: str, secret: str, email: str) -> _Session:
    now = int(time.time())
    assertion = jwt.encode({"email": email, "iat": now, "exp": now + _JWT_LIFETIME_SECONDS}, secret, algorithm="HS256")
    async with egress_client(timeout=_TIMEOUT) as client:
        resp, err = await safe_request(
            client,
            "post",
            f"{base_url}/auth/sso/to_session",
            _PROVIDER,
            "open a session",
            json={"jwt": assertion},
        )
    token = resp.json().get("session_token") if resp is not None and not err else None
    if not token:
        raise MetabaseError(
            f"Metabase refused to open a session for {email}: check that this account exists in Metabase and that "
            f"JWT authentication is enabled. {err or ''}".strip()
        )
    return _Session(base_url, token)


def parse_json_param(value: Any, name: str) -> Any:
    """Parse a JSON string parameter. Also accepts already-parsed dicts/lists."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value.strip() == "":
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON for parameter '{name}': {e}") from e


# Metabase names an aggregated column after its function ("Sum of Request Count").
# The function is noise in a legend: the axis title already says what is measured.
_AGG_PREFIXES = (
    "Cumulative sum of ",
    "Cumulative count of ",
    "Standard deviation of ",
    "Distinct values of ",
    "Average of ",
    "Median of ",
    "Variance of ",
    "Count of ",
    "Sum of ",
    "Max of ",
    "Min of ",
)


def clean_series_name(name: Any) -> str:
    """Strip the aggregation prefix Metabase prepends to a measured column."""
    text = str(name or "").strip()
    for prefix in _AGG_PREFIXES:
        if text.lower().startswith(prefix.lower()):
            stripped = text[len(prefix) :].strip()
            return stripped[:1].upper() + stripped[1:] if stripped else text
    return text


def build_dataset_query(
    database_id: int,
    source_table_id: int,
    filters_json: str | None = None,
    aggregations_json: str | None = None,
    breakouts_json: str | None = None,
    order_by_json: str | None = None,
    row_limit: int | None = None,
    joins_json: Any | None = None,
    second_stage_json: str | None = None,
) -> dict[str, Any]:
    """Assemble a legacy-MBQL dataset_query from the builder parameters."""
    inner_query: dict[str, Any] = {"source-table": source_table_id}

    filters = parse_json_param(filters_json, "filters_json")
    if filters:
        inner_query["filter"] = filters

    aggregations = parse_json_param(aggregations_json, "aggregations_json")
    if aggregations:
        inner_query["aggregation"] = aggregations

    breakouts = parse_json_param(breakouts_json, "breakouts_json")
    if breakouts:
        inner_query["breakout"] = breakouts

    order_by = parse_json_param(order_by_json, "order_by_json")
    if order_by:
        inner_query["order-by"] = order_by

    if row_limit is not None:
        inner_query["limit"] = row_limit

    joins = parse_json_param(joins_json, "joins_json")
    if joins:
        inner_query["joins"] = [
            {
                "source-table": j["source_table_id"],
                "alias": j["alias"],
                "condition": j["condition"],
                "fields": j.get("fields", "all"),
            }
            for j in joins
        ]

    second_stage = parse_json_param(second_stage_json, "second_stage_json")
    if second_stage:
        outer: dict[str, Any] = {"source-query": inner_query}
        for key in ("aggregation", "breakout", "filter", "order-by"):
            if key in second_stage:
                outer[key] = second_stage[key]
        return {"type": "query", "database": database_id, "query": outer}

    return {"type": "query", "database": database_id, "query": inner_query}


# ── House visual theme ────────────────────────────────────────────────────────
# Conventions measured on the reference dashboard:
# 139/141 charts show their values, 124 format them compactly, 141 label both axes,
# and 118 of 122 coloured series use the brand blue.

_CHART_TYPES = {"bar", "line", "area", "combo", "scatter", "waterfall", "row"}

_BRAND_COLOR = "#001BDA"

# Series colours must be written explicitly. The instance palette maps accent0 to
# the brand blue but accent1 to a purple that cannot be removed globally, so any
# chart with two or more series turns purple unless each series is pinned here.
# Purple sits last: with the palette written out, it is never reached in practice.
_SERIES_PALETTE = (
    "#001BDA",  # brand blue
    "#E6D667",  # yellow
    "#8AC3E6",  # light blue
    "#E67767",  # coral
    "#ACE68A",  # green
    "#8AE6C3",  # mint
    "#E68AC3",  # pink
    "#C38AE6",  # purple (accent1 by default — demoted)
)

_HOUSE_THEME: dict[str, Any] = {
    "graph.show_values": True,
    "graph.label_value_formatting": "compact",
    "graph.x_axis.axis_enabled": True,
    "graph.y_axis.axis_enabled": True,
}


def _apply_series_palette(
    viz: dict[str, Any],
    overwrite: bool = False,
    titles: dict[str, str] | None = None,
) -> list[Any]:
    """Pin each named series to the house palette, in declaration order.

    Only series nameable from `graph.metrics` are handled; series produced by a
    breakout are keyed by their data values, which are unknown without running
    the query.
    """
    metrics = viz.get("graph.metrics") or []
    if not metrics:
        return []
    series = dict(viz.get("series_settings") or {})
    touched = []
    for index, metric in enumerate(metrics):
        entry = dict(series.get(metric) or {})
        changed = False
        if overwrite or not entry.get("color"):
            entry["color"] = _SERIES_PALETTE[index % len(_SERIES_PALETTE)]
            changed = True
        label = (titles or {}).get(metric)
        if label and not entry.get("title"):
            entry["title"] = label
            changed = True
        if changed:
            series[metric] = entry
            touched.append(metric)
    if touched:
        viz["series_settings"] = series
    return touched


def _apply_house_theme(viz: dict[str, Any], display: str) -> dict[str, Any]:
    """Fill in house chart defaults. Caller-supplied keys always win."""
    if display in _CHART_TYPES:
        for key, value in _HOUSE_THEME.items():
            viz.setdefault(key, value)
        _apply_series_palette(viz)
    return viz


def _series_titles(metadata: list[Any]) -> dict[str, str]:
    """Legend labels without Metabase's aggregation prefix: "Sum of X" becomes "X"."""
    return {
        col["name"]: clean_series_name(col.get("display_name") or col["name"])
        for col in metadata
        if col.get("source") == "aggregation"
    }


async def _finalize_chart_series(card_id: int, display: str) -> list[Any]:
    """Name a chart's series from its result metadata, then colour them.

    Series names ("sum", "sum_2", ...) only exist once Metabase has run the card,
    so this cannot be done in the create payload. Without it `graph.metrics` stays
    empty, no colour is written, and the second series falls back to accent1 purple.
    """
    if display not in _CHART_TYPES:
        return []
    card = await api.get(f"/card/{card_id}")
    metadata = card.get("result_metadata") or []
    metrics = [c["name"] for c in metadata if c.get("source") == "aggregation"]
    if not metrics:
        return []

    viz: dict[str, Any] = dict(card.get("visualization_settings") or {})
    changed = []
    dimensions = [c["name"] for c in metadata if c.get("source") == "breakout"]
    if dimensions and not viz.get("graph.dimensions"):
        viz["graph.dimensions"] = dimensions
        changed.append("graph.dimensions")
    if not viz.get("graph.metrics"):
        viz["graph.metrics"] = metrics
        changed.append("graph.metrics")
    touched = _apply_series_palette(viz, titles=_series_titles(metadata))
    if touched:
        changed.append(f"series_settings ({', '.join(touched)})")
    if changed:
        await api.put(f"/card/{card_id}", {"visualization_settings": viz})
    return changed


# ── pMBQL (MBQL v2) → legacy MBQL (v1) conversion ─────────────────────────────
# Metabase 50+ stores some saved questions in pMBQL format:
#   {"lib/type": "mbql/query", "database": N, "stages": [{...}]}
# where `field` refs are ["field", opts, id] (opts 2nd, id 3rd) and ops carry a
# {"lib/uuid": "..."} options dict in position 1. Our PUT /card path targets the
# legacy shape {"type": "query", "database": N, "query": {...}} with `field`
# refs as ["field", id, opts]. Metabase accepts PUTs in legacy format (same as
# create_metabase_question), so we normalize v2 → v1 before applying updates.

_PMBQL_FIELD_OPT_KEYS_TO_STRIP = {"base-type", "effective-type", "lib/uuid"}


def _pmbql_field_to_legacy(field_ref: list[Any]) -> list[Any]:
    """Convert pMBQL ["field", opts, id] to legacy ["field", id, opts_or_null]."""
    if not isinstance(field_ref, list) or len(field_ref) < 3 or field_ref[0] != "field":
        return field_ref
    opts, field_id = field_ref[1], field_ref[2]
    if isinstance(opts, dict):
        legacy_opts = {k: v for k, v in opts.items() if k not in _PMBQL_FIELD_OPT_KEYS_TO_STRIP}
        return ["field", field_id, legacy_opts or None]
    return ["field", field_id, None]


def _pmbql_clause_to_legacy(clause: Any) -> Any:
    """Recursively strip pMBQL option dicts and convert field refs to legacy form."""
    if not isinstance(clause, list) or not clause:
        return clause
    op = clause[0]
    if op == "field":
        return _pmbql_field_to_legacy(clause)
    # pMBQL ops (aggregation, filter, order-by, expressions) carry an options
    # dict containing "lib/uuid" in position 1. Drop it and convert remaining args.
    if len(clause) >= 2 and isinstance(clause[1], dict) and "lib/uuid" in clause[1]:
        return [op] + [_pmbql_clause_to_legacy(c) for c in clause[2:]]
    return [op] + [_pmbql_clause_to_legacy(c) for c in clause[1:]]


def _pmbql_stage_to_legacy_query(stage: dict[str, Any]) -> dict[str, Any]:
    """Convert one pMBQL stage to a legacy MBQL 'query' dict."""
    result: dict[str, Any] = {}
    for key, val in stage.items():
        if key == "lib/type":
            continue
        if key in ("breakout", "aggregation", "order-by") and isinstance(val, list):
            result[key] = [_pmbql_clause_to_legacy(c) for c in val]
        elif key == "filter":
            result[key] = _pmbql_clause_to_legacy(val)
        else:
            result[key] = val
    return result


def _dataset_query_to_legacy(dq: Any) -> Any:
    """Normalize a dataset_query to legacy MBQL. Multi-stage → nested source-query."""
    if not isinstance(dq, dict) or "stages" not in dq:
        return dq
    stages = dq.get("stages") or []
    if not stages:
        return dq
    current = _pmbql_stage_to_legacy_query(stages[0])
    for stage in stages[1:]:
        nxt = _pmbql_stage_to_legacy_query(stage)
        nxt.pop("source-table", None)
        nxt["source-query"] = current
        current = nxt
    return {"type": "query", "database": dq.get("database"), "query": current}


def _assert_valid_dataset_query(dq: Any, context: str) -> None:
    """Guard against persisting an empty / source-less query.

    A card saved with an empty MBQL query (e.g. ``{}``) or without a
    ``source-table`` fails to execute (HTTP 400/500) and — worse — can make
    every dashboard it is placed on return HTTP 500, breaking the whole board.
    Raising here prevents the corrupt card from ever being written.
    """
    if not isinstance(dq, dict) or not dq:
        raise ValueError(f"{context}: dataset_query is empty; refusing to save a corrupt card.")
    # Native SQL queries carry their own 'native' clause and are valid as-is.
    if dq.get("type") == "native" or "native" in dq:
        return
    query = dq.get("query")
    if not isinstance(query, dict) or not query:
        raise ValueError(f"{context}: MBQL query is empty; a 'source-table' or 'source-query' is required.")
    if "source-table" not in query and "source-query" not in query:
        raise ValueError(
            f"{context}: MBQL query has no 'source-table'/'source-query'; "
            f"refusing to save a corrupt card (recreate it with create_metabase_question)."
        )


async def _run_card_query(card_id: int) -> dict[str, Any]:
    """Execute a card once to check it runs. Used for post-write self-validation.

    Returns {"ok": bool, "error": str | None}. Never raises — validation must
    not mask the write that already succeeded.
    """
    try:
        data = await api.post(f"/card/{card_id}/query", {"parameters": []})
    except MetabaseError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if data.get("status") == "failed" or data.get("error"):
        return {"ok": False, "error": data.get("error") or "query failed"}
    return {"ok": True, "error": None}


async def _archive_card(card_id: int) -> bool:
    """Archive (soft-delete) a card. Best-effort — never raises.

    Used to clean up a freshly created card that failed self-validation so a
    broken question is not left behind. Archiving is reversible from the Metabase
    trash, unlike a hard delete.
    """
    try:
        await api.put(f"/card/{card_id}", {"archived": True})
        return True
    except Exception as e:
        logger.warning(f"Failed to archive invalid card {card_id}: {e}")
        return False


# ── Dashboard filters ─────────────────────────────────────────────────────────
# Filter types measured across the instance: of ~400 temporal mappings, 398 use
# date/all-options; 625 of 671 text mappings use string/=. Those two defaults
# cover virtually every case.

_TEMPORAL_TYPES = {
    "type/Date",
    "type/DateTime",
    "type/DateTimeWithLocalTZ",
    "type/Instant",
    "type/Time",
}
_NUMERIC_TYPES = {
    "type/Integer",
    "type/BigInteger",
    "type/Float",
    "type/Decimal",
    "type/Number",
}

_DASHCARD_FIELDS = {
    "id",
    "card_id",
    "col",
    "row",
    "size_x",
    "size_y",
    "dashboard_tab_id",
    "parameter_mappings",
    "visualization_settings",
    "series",
}


def _filter_type_for(base_type: str, semantic_type: str | None) -> tuple[Any, ...] | None:
    """Pick (type, sectionId) for a column, or None if it cannot be filtered."""
    if base_type in _TEMPORAL_TYPES:
        return ("date/all-options", "date")
    if base_type == "type/Text":
        return ("string/=", "string")
    if base_type == "type/Boolean":
        return ("boolean/=", "boolean")
    if base_type in _NUMERIC_TYPES:
        if semantic_type in ("type/PK", "type/FK"):
            return ("id", "id")
        return ("number/=", "number")
    return None


def _is_native(card: dict[str, Any]) -> bool:
    """Detect a SQL card across both the legacy and MBQL 5 query shapes."""
    if card.get("query_type") == "native":
        return True
    query = card.get("dataset_query") or {}
    if query.get("type") == "native":
        return True
    stages = query.get("stages") or []
    return bool(stages) and stages[0].get("lib/type") == "mbql.stage/native"


def _card_joins(card: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the joins of a card's first stage as dicts with alias and table_id.

    Handles both the MBQL 5 shape (stages) and the legacy one (query.joins).
    Joins on another saved question have no table id and are left out.
    """
    query = card.get("dataset_query") or {}
    stages = query.get("stages")
    raw = stages[0].get("joins") or [] if stages else (query.get("query") or {}).get("joins") or []

    joins: list[dict[str, Any]] = []
    for join in raw:
        table_id = join.get("source-table")
        if not table_id:
            table_id = next(
                (st.get("source-table") for st in join.get("stages") or [] if isinstance(st.get("source-table"), int)),
                None,
            )
        if join.get("alias") and isinstance(table_id, int):
            joins.append({"alias": join["alias"], "table_id": table_id})
    return joins


async def _resolve_column(card: dict[str, Any], column: str) -> dict[str, Any] | None:
    """Locate a column of a card by name and return its field id and types.

    Reads the card's own result metadata first so joined and renamed columns
    resolve, then the source table, then the tables the card joins. A column
    found on a joined table carries the join alias, which a filter target needs
    to reach it ("join_alias" in the result, None for the card's own columns).
    """
    wanted = column.strip().lower()

    def match(entry: dict[str, Any]) -> bool:
        return wanted in {
            str(entry.get("name") or "").lower(),
            str(entry.get("display_name") or "").lower(),
        }

    def found(entry: dict[str, Any], join_alias: str | None = None) -> dict[str, Any]:
        return {
            "field_id": entry["id"],
            "base_type": entry.get("base_type"),
            "semantic_type": entry.get("semantic_type"),
            "name": entry.get("name"),
            "join_alias": join_alias,
        }

    for col in card.get("result_metadata") or []:
        if match(col) and isinstance(col.get("id"), int):
            ref = col.get("field_ref")
            options = ref[2] if isinstance(ref, list) and len(ref) > 2 and isinstance(ref[2], dict) else {}
            return found(col, options.get("join-alias"))

    table_id = card.get("table_id")
    if table_id:
        for field in (await api.get(f"/table/{table_id}/query_metadata")).get("fields") or []:
            if match(field):
                return found(field)

    for join in _card_joins(card):
        for field in (await api.get(f"/table/{join['table_id']}/query_metadata")).get("fields") or []:
            if match(field):
                return found(field, join["alias"])
    return None


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_") or "filter"


def _mapping_entry(parameter_id: str, card_id: int, found: dict[str, Any]) -> dict[str, Any]:
    """Build the parameter mapping that points a dashboard filter at a card column."""
    options: dict[str, Any] = {"base-type": found["base_type"]}
    if found.get("join_alias"):
        options["join-alias"] = found["join_alias"]
    return {
        "parameter_id": parameter_id,
        "card_id": card_id,
        # stage-number is required by MBQL 5; without it the filter is ignored.
        "target": ["dimension", ["field", found["field_id"], options], {"stage-number": 0}],
    }


# ── Tools ──────────────────────────────────────────────────────────────────────


async def list_metabase_databases() -> list[dict[str, Any]]:
    """List all databases connected to Metabase.

    Returns:
        List of dicts with keys: id, name, engine.
    """
    data = await api.get("/database")
    dbs = data.get("data", data) if isinstance(data, dict) else data
    return [{"id": d["id"], "name": d["name"], "engine": d.get("engine")} for d in dbs]


async def list_metabase_database_tables(database_id: int) -> list[dict[str, Any]]:
    """List all tables available in a database.

    Args:
        database_id: The Metabase database ID (from list_metabase_databases).

    Returns:
        List of dicts with keys: id, name, schema, display_name.
    """
    data = await api.get(f"/database/{database_id}/metadata")
    return [
        {
            "id": t["id"],
            "name": t["name"],
            "schema": t.get("schema"),
            "display_name": t.get("display_name"),
        }
        for t in data.get("tables", [])
    ]


async def get_metabase_table_metadata(table_id: int) -> list[dict[str, Any]]:
    """Get all fields (columns) of a table with their types and IDs.

    These field IDs are required when building filters, aggregations, and
    breakouts for create_metabase_question.

    Args:
        table_id: The Metabase table ID (from list_metabase_database_tables).

    Returns:
        List of dicts with keys:
          - id (int)            → use this as field_id in queries
          - name (str)          → database column name
          - display_name (str)
          - base_type (str)     → e.g. type/Text, type/Integer, type/DateTime
          - semantic_type (str | None)
          - has_field_values (str | None)
    """
    data = await api.get(f"/table/{table_id}/query_metadata")
    return [
        {
            "id": f["id"],
            "name": f["name"],
            "display_name": f.get("display_name"),
            "base_type": f.get("base_type"),
            "semantic_type": f.get("semantic_type"),
            "has_field_values": f.get("has_field_values"),
        }
        for f in data.get("fields", [])
    ]


async def resolve_metabase_table(database_id: int, table_name: str) -> dict[str, Any]:
    """Find a table by name (partial, case-insensitive) and return its ID and fields.

    Combines list_metabase_database_tables + get_metabase_table_metadata into a single call.
    If multiple tables match, returns the best match (shortest name).

    Args:
        database_id: The Metabase database ID.
        table_name:  Full or partial table name to search for (case-insensitive).

    Returns:
        Dict with keys: table_id, table_name, schema, fields.
    """
    search_term = table_name.lower().replace(" ", "_")
    data = await api.get(f"/database/{database_id}/metadata")
    tables = data.get("tables", [])
    matches = [t for t in tables if search_term in t["name"].lower()]

    if not matches:
        return {"error": f"No table matching '{table_name}' found in database {database_id}"}

    best = next((t for t in matches if t["name"].lower() == search_term), None)
    if not best:
        best = min(matches, key=lambda t: len(t["name"]))

    field_data = await api.get(f"/table/{best['id']}/query_metadata")
    fields = [
        {
            "id": f["id"],
            "name": f["name"],
            "display_name": f.get("display_name"),
            "base_type": f.get("base_type"),
            "semantic_type": f.get("semantic_type"),
        }
        for f in field_data.get("fields", [])
    ]
    logger.info(f"Resolved '{table_name}' → id={best['id']} ({best['name']}) {len(fields)} fields")
    return {
        "table_id": best["id"],
        "table_name": best["name"],
        "schema": best.get("schema"),
        "fields": fields,
    }


async def list_metabase_collections() -> list[dict[str, Any]]:
    """List all collections in Metabase where questions can be saved.

    Returns:
        List of dicts with keys: id, name, slug, location.
    """
    data = await api.get("/collection")
    items = data if isinstance(data, list) else data.get("data", [])
    return [
        {
            "id": c["id"],
            "name": c["name"],
            "slug": c.get("slug"),
            "location": c.get("location"),
        }
        for c in items
    ]


async def create_metabase_question(
    name: str,
    database_id: int,
    source_table_id: int,
    display: str = "bar",
    filters_json: str | None = None,
    aggregations_json: str | None = None,
    breakouts_json: str | None = None,
    order_by_json: str | None = None,
    row_limit: int | None = None,
    joins_json: Any | None = None,
    second_stage_json: str | None = None,
    visualization_settings_json: str | None = None,
    x_axis_title: str | None = None,
    y_axis_title: str | None = None,
    collection_id: int | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Create a new Metabase question (card) using the structured query builder.

    All *_json parameters accept JSON strings. Always use field IDs from get_metabase_table_metadata.

    ── AXES — MANDATORY FOR CHART TYPES ──────────────────────────────────────
    For bar, line, area, combo, scatter, waterfall: ALWAYS provide x_axis_title
    and y_axis_title. Without them the chart renders with unlabelled axes.

    Example for a "Stars per week" bar chart:
      x_axis_title = "Week"
      y_axis_title = "Stars"

    ── Display types ──────────────────────────────────────────────────────────
    "bar", "line", "area", "pie", "row", "combo", "scatter", "table",
    "scalar", "smartscalar", "pivot", "funnel", "waterfall", "gauge", "progress"

    ── filters_json ──────────────────────────────────────────────────────────
      Equality:        ["=",        ["field", 42, null], "active"]
      Multiple values: ["=",        ["field", 42, null], "a", "b", "c"]
      Contains:        ["contains", ["field", 42, null], "foo"]
      Numeric range:   [">",        ["field", 99, null], 100]
      Date relative:   ["time-interval", ["field", 7, null], -30, "day"]
      Compound:        ["and", ["=", ["field", 1, null], "X"], [">", ["field", 2, null], 0]]

    ── aggregations_json ─────────────────────────────────────────────────────
      [["count"]]
      [["sum", ["field", 99, null]]]
      [["avg", ["field", 99, null]]]
      [["distinct", ["field", 99, null]]]
      [["count"], ["sum", ["field", 99, null]]]

    ── breakouts_json ────────────────────────────────────────────────────────
      [["field", 42, null]]
      [["field", 7, {"temporal-unit": "week"}]]
      [["field", 7, {"temporal-unit": "month"}]]
      [["field", 1, null], ["field", 2, null]]

    ── order_by_json ─────────────────────────────────────────────────────────
      [["asc", ["field", 42, null]]]
      [["desc", ["field", 42, null]]]

    ── joins_json ────────────────────────────────────────────────────────────
      [{"source_table_id": 999, "alias": "T2",
        "condition": ["=", ["field", 42, null], ["field", 99, {"join-alias": "T2"}]],
        "fields": "all"}]

    ── second_stage_json ─────────────────────────────────────────────────────
      {"aggregation": [["avg", ["field", "sum", {"base-type": "type/Float"}]]],
       "breakout": [["field", "TIMEU~1", {"temporal-unit": "month", "base-type": "type/DateTime"}]]}

    ── visualization_settings_json ───────────────────────────────────────────
      {"graph.show_goal": true, "graph.goal_value": 1000}
      {"stackable.stack_type": "stacked"}
      Use x_axis_title / y_axis_title instead of setting axis titles here.

    Args:
        name:                        Title of the question.
        database_id:                 ID of the database (from list_metabase_databases).
        source_table_id:             ID of the source table (from list_metabase_database_tables).
        display:                     Visualization type (default: "bar").
        filters_json:                JSON filter clause (optional).
        aggregations_json:           JSON list of aggregation clauses (optional).
        breakouts_json:              JSON list of breakout (GROUP BY) fields (optional).
        order_by_json:               JSON list of ORDER BY clauses (optional).
        row_limit:                   Maximum number of rows (optional).
        joins_json:                  JSON list of join clauses (optional).
        second_stage_json:           JSON object for second aggregation stage (optional).
        visualization_settings_json: JSON object for extra chart display options (optional).
        x_axis_title:                Label for the X axis — REQUIRED for bar/line/area/combo/scatter.
        y_axis_title:                Label for the Y axis — REQUIRED for bar/line/area/combo/scatter.
        collection_id:               Collection to save the question in (optional).
        description:                 Optional description.

    Returns:
        Dict with keys: id, name, display, collection_id, url, dataset_query,
        and "valid" (bool). If the card fails self-validation it is archived
        automatically and the dict also carries "validation_error" and
        "archived" (bool) — do NOT add such a card to a dashboard.
    """
    dataset_query = build_dataset_query(
        database_id=database_id,
        source_table_id=source_table_id,
        filters_json=filters_json,
        aggregations_json=aggregations_json,
        breakouts_json=breakouts_json,
        order_by_json=order_by_json,
        row_limit=row_limit,
        joins_json=joins_json,
        second_stage_json=second_stage_json,
    )

    viz_settings = parse_json_param(visualization_settings_json, "visualization_settings_json") or {}

    _apply_house_theme(viz_settings, display)

    # Inject axis titles for chart types that need them
    if display in _CHART_TYPES:
        if x_axis_title and "graph.x_axis.title_text" not in viz_settings:
            viz_settings["graph.x_axis.title_text"] = x_axis_title
            viz_settings["graph.x_axis.axis_enabled"] = True
        if y_axis_title and "graph.y_axis.title_text" not in viz_settings:
            viz_settings["graph.y_axis.title_text"] = y_axis_title
            viz_settings["graph.y_axis.axis_enabled"] = True

    body: dict[str, Any] = {
        "name": name,
        "dataset_query": dataset_query,
        "display": display,
        "visualization_settings": viz_settings,
    }
    if collection_id is not None:
        body["collection_id"] = collection_id
    if description:
        body["description"] = description

    # Never write a corrupt/empty query — it breaks the card and any dashboard.
    _assert_valid_dataset_query(dataset_query, f"create_metabase_question '{name}'")

    result = await api.post("/card", body)
    logger.info(f"Created question id={result['id']} name={result['name']}")
    response = {
        "id": result["id"],
        "name": result["name"],
        "display": result["display"],
        "collection_id": result.get("collection_id"),
        "url": f"{api.base_url}/question/{result['id']}",
        "dataset_query": result.get("dataset_query"),
    }
    # Self-validation: run the fresh card once. A card that fails to execute
    # must not be placed on a dashboard. If it is invalid, archive it right
    # away so no broken question is left behind.
    check = await _run_card_query(result["id"])
    response["valid"] = check["ok"]
    if not check["ok"]:
        response["validation_error"] = check["error"]
        response["archived"] = await _archive_card(result["id"])
        logger.warning(
            f"Created card {result['id']} FAILED validation and was "
            f"{'archived' if response['archived'] else 'left in place (archive failed)'}: "
            f"{check['error']}"
        )
    else:
        response["styled"] = await _finalize_chart_series(result["id"], result["display"])
    return response


async def update_metabase_question(
    card_id: int,
    name: str | None = None,
    display: str | None = None,
    filters_json: str | None = None,
    aggregations_json: str | None = None,
    breakouts_json: str | None = None,
    order_by_json: str | None = None,
    row_limit: int | None = None,
    visualization_settings_json: str | None = None,
    x_axis_title: str | None = None,
    y_axis_title: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Update fields of an existing question/card.

    Only the parameters you provide will be changed. Fetch the current card
    with read_metabase_question first to inspect it before updating.

    Use x_axis_title / y_axis_title to fix missing axis labels on existing charts.

    Args:
        card_id:                     ID of the card to update.
        name:                        New title (optional).
        display:                     New visualization type (optional).
        filters_json:                Replace filter clause (optional).
        aggregations_json:           Replace aggregations (optional).
        breakouts_json:              Replace breakouts (optional).
        order_by_json:               Replace order-by (optional).
        row_limit:                   Replace row limit (optional).
        visualization_settings_json: Replace vis settings (optional).
        x_axis_title:                Set or fix the X-axis label (optional).
        y_axis_title:                Set or fix the Y-axis label (optional).
        description:                 New description (optional).

    Returns:
        Updated card dict: id, name, display, url. When the query changed it
        also carries "valid" (bool) and, on failure, "validation_error".
        Unlike create_metabase_question, a failed update is NOT auto-archived (the card
        may have been valid before) — inspect and fix or delete it manually.
    """
    current = await api.get(f"/card/{card_id}")
    body: dict[str, Any] = {}

    if name is not None:
        body["name"] = name
    if display is not None:
        body["display"] = display
    if description is not None:
        body["description"] = description

    # Merge viz settings: start from explicit JSON, then inject axis titles
    viz = parse_json_param(visualization_settings_json, "visualization_settings_json")
    if viz is not None or x_axis_title is not None or y_axis_title is not None:
        # Base: existing settings merged with any explicit JSON override
        current_viz = current.get("visualization_settings", {}) or {}
        merged_viz = {**current_viz, **(viz or {})}
        current_display = display or current.get("display", "")
        # Only re-theme when the caller switches display type; otherwise a plain
        # rename would silently restore settings the user removed on purpose.
        if display is not None:
            _apply_house_theme(merged_viz, current_display)
        if current_display in _CHART_TYPES:
            if x_axis_title:
                merged_viz["graph.x_axis.title_text"] = x_axis_title
                merged_viz["graph.x_axis.axis_enabled"] = True
            if y_axis_title:
                merged_viz["graph.y_axis.title_text"] = y_axis_title
                merged_viz["graph.y_axis.axis_enabled"] = True
        body["visualization_settings"] = merged_viz

    query_params = [filters_json, aggregations_json, breakouts_json, order_by_json, row_limit]
    if any(p is not None for p in query_params):
        dq_raw = current.get("dataset_query", {})
        was_pmbql = isinstance(dq_raw, dict) and "stages" in dq_raw
        if was_pmbql:
            logger.info(f"Card {card_id}: converting pMBQL dataset_query to legacy MBQL before update")
        dq = _dataset_query_to_legacy(dq_raw) if was_pmbql else dict(dq_raw)
        inner = dict(dq.get("query", {}))

        for param_val, param_name, inner_key in [
            (filters_json, "filters_json", "filter"),
            (aggregations_json, "aggregations_json", "aggregation"),
            (breakouts_json, "breakouts_json", "breakout"),
            (order_by_json, "order_by_json", "order-by"),
        ]:
            parsed = parse_json_param(param_val, param_name)
            if parsed is not None:
                inner[inner_key] = parsed

        if row_limit is not None:
            inner["limit"] = row_limit

        dq["query"] = inner
        body["dataset_query"] = dq

    # Never persist a corrupt/empty query. When the stored card is already
    # corrupt (empty dataset_query) this raises a clear, actionable error
    # instead of silently writing a card that breaks the dashboard.
    if "dataset_query" in body:
        _assert_valid_dataset_query(body["dataset_query"], f"update_metabase_question card {card_id}")

    result = await api.put(f"/card/{card_id}", body)
    response = {
        "id": result["id"],
        "name": result["name"],
        "display": result["display"],
        "url": f"{api.base_url}/question/{result['id']}",
    }
    # Self-validation only when the query changed (viz/name-only edits are safe).
    if "dataset_query" in body:
        check = await _run_card_query(card_id)
        response["valid"] = check["ok"]
        if not check["ok"]:
            response["validation_error"] = check["error"]
            logger.warning(f"Updated card {card_id} FAILED validation: {check['error']}")
    return response


async def update_metabase_question_theme(card_id: int, overwrite_colors: bool = False) -> dict[str, Any]:
    """Restyle an existing chart with the house visual conventions.

    Applies the defaults measured on the reference dashboard: values
    shown on the chart, compact number formatting, both axes enabled, and each
    series pinned to the house palette starting with the brand blue. Existing
    settings are preserved — only missing keys are added.

    Args:
        card_id:          ID of the card to restyle.
        overwrite_colors: Repaint series that already carry a colour. Off by
                          default so deliberate colour choices survive.

    Returns:
        Dict with keys: id, name, display, applied (settings added), skipped.
    """
    card = await api.get(f"/card/{card_id}")
    display = card.get("display", "")
    if display not in _CHART_TYPES:
        return {
            "id": card_id,
            "name": card.get("name"),
            "display": display,
            "applied": [],
            "skipped": f"display '{display}' is not a chart type; nothing to theme.",
        }

    viz: dict[str, Any] = dict(card.get("visualization_settings") or {})
    applied = [key for key in _HOUSE_THEME if key not in viz]

    metadata = card.get("result_metadata") or []
    if not viz.get("graph.dimensions"):
        dimensions = [c["name"] for c in metadata if c.get("source") == "breakout"]
        if dimensions:
            viz["graph.dimensions"] = dimensions
            applied.append("graph.dimensions")
    if not viz.get("graph.metrics"):
        metrics = [c["name"] for c in metadata if c.get("source") == "aggregation"]
        if metrics:
            viz["graph.metrics"] = metrics
            applied.append("graph.metrics")

    touched = _apply_series_palette(viz, overwrite=overwrite_colors, titles=_series_titles(metadata))
    _apply_house_theme(viz, display)
    if touched:
        applied.append(f"series_settings ({', '.join(touched)})")

    if not applied:
        return {
            "id": card_id,
            "name": card.get("name"),
            "display": display,
            "applied": [],
            "skipped": "already matches the house theme.",
        }

    result = await api.put(f"/card/{card_id}", {"visualization_settings": viz})
    return {
        "id": result["id"],
        "name": result["name"],
        "display": result["display"],
        "applied": applied,
        "url": f"{api.base_url}/question/{card_id}",
    }


async def read_metabase_question(card_id: int) -> dict[str, Any]:
    """Retrieve the full definition of an existing question/card.

    Useful to inspect current filters/aggregations before calling update_metabase_question.

    Args:
        card_id: ID of the card.

    Returns:
        Full card object including dataset_query, display, visualization_settings.
    """
    data = await api.get(f"/card/{card_id}")
    return {
        "id": data["id"],
        "name": data["name"],
        "display": data["display"],
        "description": data.get("description"),
        "collection_id": data.get("collection_id"),
        "visualization_settings": data.get("visualization_settings"),
        "dataset_query": data.get("dataset_query"),
        "url": f"{api.base_url}/question/{data['id']}",
    }


async def run_metabase_question(card_id: int, row_limit: int = 10) -> dict[str, Any]:
    """Run a question and return a preview of its results.

    Args:
        card_id:   ID of the card to run.
        row_limit: Maximum rows to return (default 10, max 2000).

    Returns:
        Dict with keys: columns, rows, row_count, status, error.
    """
    row_limit = min(max(1, row_limit), 2000)
    try:
        data = await api.post(f"/card/{card_id}/query", {"parameters": []})
    except MetabaseError as e:
        return {"columns": [], "rows": [], "row_count": 0, "status": "failed", "error": str(e)}

    result_data = data.get("data", {})
    cols = [c.get("name") for c in result_data.get("cols", [])]
    rows = result_data.get("rows", [])[:row_limit]
    return {
        "columns": cols,
        "rows": rows,
        "row_count": result_data.get("rows_count", len(rows)),
        "status": data.get("status", "completed"),
        "error": data.get("error"),
    }


async def list_metabase_questions(collection_id: int | None = None, search_query: str = "") -> list[dict[str, Any]]:
    """List existing questions/cards, optionally filtered by collection or text search.

    Args:
        collection_id: Filter by collection (optional). Use 0 for root.
        search_query:  Text to search across question names (optional).

    Returns:
        List of dicts with keys: id, name, display, collection_id, description.
    """
    if search_query:
        data = await api.get("/search", params={"q": search_query, "models": "card"})
        items = data.get("data", [])
    elif collection_id is not None:
        cid = "root" if collection_id == 0 else collection_id
        data = await api.get(f"/collection/{cid}/items", params={"models": "card"})
        items = [i.get("data", i) for i in data.get("data", [])]
    else:
        items = await api.get("/card") or []

    return [
        {
            "id": c["id"],
            "name": c["name"],
            "display": c.get("display"),
            "collection_id": c.get("collection_id"),
            "description": c.get("description"),
        }
        for c in items
        if isinstance(c, dict) and c.get("id")
    ]


async def parse_metabase_dashboard_url(url: str) -> dict[str, Any]:
    """Extract the dashboard ID and tab ID from a Metabase dashboard URL.

    Supports URLs like:
      https://metabase.example.com/dashboard/247-my-dashboard?tab=487-my-tab

    Args:
        url: Full Metabase dashboard URL.

    Returns:
        Dict with keys: dashboard_id, tab_id, dashboard_slug, tab_slug.
    """
    result: dict[str, Any] = {
        "dashboard_id": None,
        "tab_id": None,
        "dashboard_slug": None,
        "tab_slug": None,
    }
    m = re.search(r"/dashboard/(\d+)([^?#]*)", url)
    if m:
        result["dashboard_id"] = int(m.group(1))
        result["dashboard_slug"] = m.group(2).lstrip("-") or None

    m = re.search(r"[?&]tab=(\d+)([^&#]*)", url)
    if m:
        result["tab_id"] = int(m.group(1))
        result["tab_slug"] = m.group(2).lstrip("-") or None

    logger.info(f"Parsed URL → {result}")
    return result


async def list_metabase_dashboards(query: str = "") -> list[dict[str, Any]]:
    """Search for dashboards in Metabase.

    Args:
        query: Optional search string. Leave empty to list recent dashboards.

    Returns:
        List of dicts with keys: id, name, description, collection_id.
    """
    if query:
        data = await api.get("/search", params={"q": query, "models": "dashboard"})
        items = data.get("data", [])
    else:
        items = await api.get("/dashboard")
        if isinstance(items, dict):
            items = items.get("data", [])
    return [
        {
            "id": d["id"],
            "name": d["name"],
            "description": d.get("description"),
            "collection_id": d.get("collection_id"),
        }
        for d in items
        if d.get("model", "dashboard") == "dashboard" or "model" not in d
    ]


async def read_metabase_dashboard(dashboard_id: int) -> dict[str, Any]:
    """Get full details of a dashboard, including its tabs.

    Args:
        dashboard_id: The dashboard ID.

    Returns:
        Dict with keys: id, name, description, tabs, cards_count.
    """
    data = await api.get(f"/dashboard/{dashboard_id}")
    tabs = [{"id": t["id"], "name": t["name"], "position": t.get("position", 0)} for t in data.get("tabs", [])]
    return {
        "id": data["id"],
        "name": data["name"],
        "description": data.get("description"),
        "tabs": tabs,
        "cards_count": len(data.get("dashcards", [])),
    }


async def list_metabase_dashboard_cards(dashboard_id: int) -> list[dict[str, Any]]:
    """List all cards placed on a dashboard with their positions and tab assignments.

    Useful to find free grid positions before calling add_card_to_metabase_dashboard.

    Args:
        dashboard_id: ID of the dashboard.

    Returns:
        List of dicts with keys: dashcard_id, card_id, card_name, tab_id, col, row, size_x, size_y.
    """
    data = await api.get(f"/dashboard/{dashboard_id}")
    dashcards = data.get("dashcards", [])
    result = []
    for dc in dashcards:
        card = dc.get("card") or {}
        dc_tab = dc.get("dashboard_tab_id") or dc.get("tab_id")
        result.append(
            {
                "dashcard_id": dc.get("id"),
                "card_id": card.get("id"),
                "card_name": card.get("name"),
                "tab_id": dc_tab,
                "col": dc.get("col"),
                "row": dc.get("row"),
                "size_x": dc.get("size_x"),
                "size_y": dc.get("size_y"),
            }
        )
    return result


async def add_card_to_metabase_dashboard(
    dashboard_id: int,
    card_id: int,
    col: int = 0,
    row: int = 0,
    size_x: int = 12,
    size_y: int = 8,
    tab_id: int | None = None,
) -> dict[str, Any]:
    """Add an existing question/card to a dashboard, optionally on a specific tab.

    The grid is 24 columns wide. Typical widths: size_x=24 (full), 12 (half), 8 (third).

    Args:
        dashboard_id: ID of the target dashboard.
        card_id:      ID of the question/card to add.
        col:          Column position (0-23). Default 0.
        row:          Row position (0-based). Default 0.
        size_x:       Width in grid columns (default 12).
        size_y:       Height in grid rows (default 8).
        tab_id:       Dashboard tab ID. If None, added to the default tab.

    Returns:
        Dict with keys: dashcard_id, card_id, dashboard_id, tab_id, col, row.
    """
    current = await api.get(f"/dashboard/{dashboard_id}")
    existing_dashcards = current.get("dashcards", [])
    existing_ids = {dc["id"] for dc in existing_dashcards}

    kept: list[dict[str, Any]] = []
    for dc in existing_dashcards:
        entry = {k: v for k, v in dc.items() if k in _DASHCARD_FIELDS}
        if not entry.get("card_id") and dc.get("card"):
            entry["card_id"] = dc["card"].get("id")
        kept.append(entry)

    new_dashcard: dict[str, Any] = {
        "id": -1,
        "card_id": card_id,
        "col": col,
        "row": row,
        "size_x": size_x,
        "size_y": size_y,
        "parameter_mappings": [],
        "visualization_settings": {},
    }
    if tab_id is not None:
        new_dashcard["dashboard_tab_id"] = tab_id
    kept.append(new_dashcard)

    tabs = current.get("tabs", [])
    result = await api.put(f"/dashboard/{dashboard_id}", {"dashcards": kept, "tabs": tabs})

    result_dashcards = result.get("dashcards", [])
    new_dc: dict[str, Any] = next((dc for dc in result_dashcards if dc.get("id") not in existing_ids), {})
    logger.info(f"Added card {card_id} to dashboard {dashboard_id} → dashcard_id={new_dc.get('id')}")
    return {
        "dashcard_id": new_dc.get("id"),
        "card_id": card_id,
        "dashboard_id": dashboard_id,
        "tab_id": tab_id,
        "col": col,
        "row": row,
    }


async def list_metabase_dashboard_filters(dashboard_id: int) -> list[dict[str, Any]]:
    """List the global filters of a dashboard and the cards each one drives.

    Args:
        dashboard_id: The dashboard ID.

    Returns:
        List of dicts with keys: id, name, slug, type, section, wired_cards.
    """
    data = await api.get(f"/dashboard/{dashboard_id}")
    wired: dict[str, list[int]] = {}
    for dashcard in data.get("dashcards") or []:
        for mapping in dashcard.get("parameter_mappings") or []:
            wired.setdefault(mapping.get("parameter_id"), []).append(mapping.get("card_id"))
    return [
        {
            "id": param.get("id"),
            "name": param.get("name"),
            "slug": param.get("slug"),
            "type": param.get("type"),
            "section": param.get("sectionId"),
            "wired_cards": wired.get(param.get("id"), []),
        }
        for param in data.get("parameters") or []
    ]


async def add_metabase_dashboard_filter(
    dashboard_id: int,
    column: str,
    name: str | None = None,
    filter_type: str | None = None,
    tab_id: int | None = None,
    card_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Create a global filter on a dashboard and wire it to every matching card.

    The filter type is derived from the column's own type: temporal columns get
    a full date picker, text gets an equality filter, booleans a toggle, primary
    and foreign keys an ID filter. Cards that do not expose the column are left
    untouched and reported back.

    SQL cards cannot be wired: a filter can only target a variable declared in
    their query, so they are skipped and listed under `skipped`.

    Args:
        dashboard_id: The dashboard ID.
        column:       Column name to filter on, e.g. "period_start_date".
        name:         Filter label shown to users. Defaults to the column name.
        filter_type:  Override the derived type, e.g. "string/contains".
        tab_id:       Restrict wiring to a single tab.
        card_ids:     Restrict wiring to specific cards.

    Returns:
        Dict with keys: dashboard_id, filter, wired, skipped, url.
    """
    current = await api.get(f"/dashboard/{dashboard_id}")
    dashcards = current.get("dashcards") or []

    resolved: dict[int, dict[str, Any]] = {}
    skipped: list[dict[str, Any]] = []
    for dashcard in dashcards:
        card = dashcard.get("card") or {}
        card_id = dashcard.get("card_id") or card.get("id")
        if card_id is None:
            continue
        if tab_id is not None and dashcard.get("dashboard_tab_id") != tab_id:
            continue
        if card_ids is not None and card_id not in card_ids:
            continue
        if _is_native(card):
            skipped.append(
                {
                    "card_id": card_id,
                    "name": card.get("name"),
                    "reason": "SQL card: needs a template variable in its query",
                }
            )
            continue
        found = await _resolve_column(card, column)
        if not found:
            skipped.append({"card_id": card_id, "name": card.get("name"), "reason": f"no column named '{column}'"})
            continue
        resolved[dashcard["id"]] = found

    if not resolved:
        return {
            "dashboard_id": dashboard_id,
            "error": f"No card exposes a column named '{column}'.",
            "skipped": skipped,
        }

    sample = next(iter(resolved.values()))
    derived = _filter_type_for(sample["base_type"], sample.get("semantic_type"))
    if filter_type:
        param_type = filter_type
        section = (derived or (None, None))[1] or filter_type.split("/")[0]
    elif derived:
        param_type, section = derived
    else:
        return {
            "dashboard_id": dashboard_id,
            "error": f"Column '{column}' has type {sample['base_type']}, "
            "which maps to no filter widget. Pass filter_type to force one.",
            "skipped": skipped,
        }

    label = name or sample["name"] or column
    existing_slugs = {p.get("slug") for p in current.get("parameters") or []}
    slug = _slugify(label)
    while slug in existing_slugs:
        slug = f"{slug}_1"
    parameter = {
        "id": uuid.uuid4().hex[:8],
        "name": label,
        "slug": slug,
        "type": param_type,
        "sectionId": section,
    }

    kept: list[dict[str, Any]] = []
    wired: list[dict[str, Any]] = []
    for dashcard in dashcards:
        entry = {k: v for k, v in dashcard.items() if k in _DASHCARD_FIELDS}
        if not entry.get("card_id") and dashcard.get("card"):
            entry["card_id"] = dashcard["card"].get("id")
        found = resolved.get(dashcard["id"])
        if found:
            mappings = list(entry.get("parameter_mappings") or [])
            mappings.append(_mapping_entry(parameter["id"], entry["card_id"], found))
            entry["parameter_mappings"] = mappings
            wired.append({"card_id": entry["card_id"], "column": found["name"], "field_id": found["field_id"]})
        kept.append(entry)

    await api.put(
        f"/dashboard/{dashboard_id}",
        {
            "parameters": (current.get("parameters") or []) + [parameter],
            "dashcards": kept,
            "tabs": current.get("tabs", []),
        },
    )
    logger.info(f"Added filter '{label}' ({param_type}) to dashboard {dashboard_id}")
    return {
        "dashboard_id": dashboard_id,
        "filter": parameter,
        "wired": wired,
        "skipped": skipped,
        "url": f"{api.base_url}/dashboard/{dashboard_id}",
    }


async def map_metabase_dashboard_filter(
    dashboard_id: int,
    filter_id: str,
    columns: list[str],
    tab_id: int | None = None,
    card_ids: list[int] | None = None,
    dry_run: bool = False,
    rewire: bool = False,
) -> dict[str, Any]:
    """Wire an EXISTING dashboard filter to the cards that expose a column.

    Unlike add_metabase_dashboard_filter, this never creates a filter: it adds mappings
    for a filter that is already on the dashboard (for example one wired to
    other tabs only). Cards already mapped for this filter are left untouched,
    so the call can be repeated safely, unless rewire is set.

    For each card the columns are tried in the given order and the first one
    the card exposes is used, so one call can cover cards whose date column is
    named differently. A column that lives on a table the card joins is
    reached through the join alias. SQL cards are skipped (a filter needs a
    template variable in their query).

    Use dry_run=True to see what would be wired without changing the
    dashboard: wiring is visible to everyone who opens it.

    Args:
        dashboard_id: The dashboard ID.
        filter_id:    The filter's id, slug or name, as in list_metabase_dashboard_filters.
        columns:      Candidate column names, in order of preference.
        tab_id:       Restrict wiring to a single tab.
        card_ids:     Restrict wiring to specific cards.
        dry_run:      Report what would be wired, write nothing.
        rewire:       Replace the existing mapping of cards already wired to
                      this filter (for example one that misses a join alias).
                      A card whose column is not found keeps its mapping.

    Returns:
        Dict with keys: dashboard_id, filter, wired, already_wired, skipped,
        dry_run, url. Each wired entry has replaced=True when it replaced a
        previous mapping.
    """
    current = await api.get(f"/dashboard/{dashboard_id}")
    parameters = current.get("parameters") or []

    key = filter_id.strip().lower()
    matches = [
        p
        for p in parameters
        if key in {str(p.get("id") or "").lower(), str(p.get("slug") or "").lower(), str(p.get("name") or "").lower()}
    ]
    if not matches:
        return {
            "dashboard_id": dashboard_id,
            "error": f"No filter '{filter_id}' on this dashboard. Use add_metabase_dashboard_filter to create one.",
            "available": [{"id": p.get("id"), "name": p.get("name")} for p in parameters],
        }
    if len(matches) > 1:
        return {
            "dashboard_id": dashboard_id,
            "error": f"'{filter_id}' matches several filters; pass the id.",
            "matches": [{"id": p.get("id"), "name": p.get("name")} for p in matches],
        }
    parameter = matches[0]

    kept: list[dict[str, Any]] = []
    wired: list[dict[str, Any]] = []
    already: list[int] = []
    skipped: list[dict[str, Any]] = []
    for dashcard in current.get("dashcards") or []:
        entry = {k: v for k, v in dashcard.items() if k in _DASHCARD_FIELDS}
        card = dashcard.get("card") or {}
        card_id = dashcard.get("card_id") or card.get("id")
        if not entry.get("card_id") and card_id is not None:
            entry["card_id"] = card_id
        kept.append(entry)

        if card_id is None:
            continue
        if tab_id is not None and dashcard.get("dashboard_tab_id") != tab_id:
            continue
        if card_ids is not None and card_id not in card_ids:
            continue
        if _is_native(card):
            skipped.append(
                {
                    "card_id": card_id,
                    "name": card.get("name"),
                    "reason": "SQL card: needs a template variable in its query",
                }
            )
            continue

        mappings = list(entry.get("parameter_mappings") or [])
        has_mapping = any(m.get("parameter_id") == parameter["id"] for m in mappings)
        if has_mapping and not rewire:
            already.append(card_id)
            continue

        found = None
        for column in columns:
            found = await _resolve_column(card, column)
            if found:
                break
        if not found:
            skipped.append(
                {"card_id": card_id, "name": card.get("name"), "reason": f"none of the columns {columns} found"}
            )
            continue

        mappings = [m for m in mappings if m.get("parameter_id") != parameter["id"]]
        mappings.append(_mapping_entry(parameter["id"], card_id, found))
        entry["parameter_mappings"] = mappings
        wired.append(
            {
                "card_id": card_id,
                "name": card.get("name"),
                "column": found["name"],
                "field_id": found["field_id"],
                "join_alias": found.get("join_alias"),
                "replaced": has_mapping,
            }
        )

    if wired and not dry_run:
        await api.put(
            f"/dashboard/{dashboard_id}",
            {
                "parameters": parameters,
                "dashcards": kept,
                "tabs": current.get("tabs", []),
            },
        )
        logger.info(f"Wired filter '{parameter.get('name')}' to {len(wired)} cards of dashboard {dashboard_id}")
    return {
        "dashboard_id": dashboard_id,
        "filter": {"id": parameter.get("id"), "name": parameter.get("name"), "type": parameter.get("type")},
        "wired": wired,
        "already_wired": already,
        "skipped": skipped,
        "dry_run": dry_run,
        "url": f"{api.base_url}/dashboard/{dashboard_id}",
    }


# ── Registration ───────────────────────────────────────────────────────────────

_TOOLS: tuple[tuple[Callable[..., Any], ToolEffects, int], ...] = (
    (list_metabase_databases, Effects.READ, 1),
    (list_metabase_database_tables, Effects.READ, 1),
    (get_metabase_table_metadata, Effects.READ, 1),
    (resolve_metabase_table, Effects.READ, 0),
    (list_metabase_collections, Effects.READ, 2),
    (create_metabase_question, Effects.ADDS, 1),
    (update_metabase_question, Effects.CHANGES, 1),
    (update_metabase_question_theme, Effects.CHANGES, 2),
    (read_metabase_question, Effects.READ, 1),
    (run_metabase_question, Effects.READ, 0),
    (list_metabase_questions, Effects.READ, 0),
    (parse_metabase_dashboard_url, Effects.READ, 2),
    (list_metabase_dashboards, Effects.READ, 0),
    (read_metabase_dashboard, Effects.READ, 1),
    (list_metabase_dashboard_cards, Effects.READ, 1),
    (add_card_to_metabase_dashboard, Effects.CHANGES, 1),
    (list_metabase_dashboard_filters, Effects.READ, 2),
    (add_metabase_dashboard_filter, Effects.CHANGES, 2),
    (map_metabase_dashboard_filter, Effects.CHANGES, 2),
)

_JSON_TYPES: dict[Any, str] = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _property_schema(annotation: Any) -> dict[str, Any]:
    if get_origin(annotation) in (Union, types.UnionType):
        annotation = next(a for a in get_args(annotation) if a is not type(None))
    if get_origin(annotation) is list:
        return {"type": "array", "items": _property_schema(get_args(annotation)[0])}
    # ``Any`` parameters take a JSON string.
    return {"type": _JSON_TYPES.get(annotation, "string")}


def _input_schema(fn: Callable[..., Any]) -> dict[str, Any]:
    hints = get_type_hints(fn)
    parameters = inspect.signature(fn).parameters
    return {
        "type": "object",
        "properties": {name: _property_schema(hints[name]) for name in parameters},
        "required": [name for name, p in parameters.items() if p.default is inspect.Parameter.empty],
    }


def _as_person(
    fn: Callable[..., Awaitable[Any]], session_for_person: Callable[[], Awaitable[_Session]]
) -> Callable[..., Awaitable[str]]:
    """Run *fn* with the session of the person asking and render its result."""

    @functools.wraps(fn)
    async def handler(**kwargs: Any) -> str:
        try:
            reset = _session.set(await session_for_person())
            try:
                result = await fn(**kwargs)
            finally:
                _session.reset(reset)
        except (MetabaseError, ValueError) as exc:
            return f"Error: {exc}"
        return json.dumps(result, default=str, ensure_ascii=False)

    return handler


async def check_connection(base_url: str, secret: str, person_id: str, *, allow_local_accounts: bool) -> dict[str, str]:
    """Open a session for the person testing the integration."""
    try:
        email = await _present_email(person_id, allow_local_accounts=allow_local_accounts)
        await _open_session(base_url, secret, email)
    except MetabaseError as exc:
        return {"status": "error", "message": str(exc)}
    return {"status": "ok", "message": f"Opened a Metabase session for {email}."}


def build_tools(
    token: str,
    executor: CallableToolExecutor,
    *,
    person_id: str = "",
    allow_local_accounts: bool = False,
    **_kwargs: Any,
) -> list[ToolDefinition]:
    """Build the Metabase tools of one run.

    The token format is ``base_url||jwt_secret``. *person_id* is the user the
    run is for; without one that is signed in, every call is refused.
    """
    base_url, secret = parse_compound_token(token, 2, greedy_last=True)
    if not base_url or not secret:
        logger.warning("Metabase integration needs a base URL and a JWT secret; no tools built.")
        return []
    base_url = base_url.rstrip("/")
    opened: dict[str, _Session] = {}

    async def session_for_person() -> _Session:
        # Checked on every call: the person, not the toolset, holds the right.
        email = await _present_email(person_id, allow_local_accounts=allow_local_accounts)
        if email not in opened:
            opened[email] = await _open_session(base_url, secret, email)
        return opened[email]

    definitions = []
    for fn, effects, priority in _TOOLS:
        executor.register(fn.__name__, _as_person(fn, session_for_person))
        definitions.append(
            ToolDefinition(
                name=fn.__name__,
                effects=effects,
                description=inspect.getdoc(fn) or fn.__name__,
                input_schema=_input_schema(fn),
                source="integration:metabase",
                priority=priority,
            )
        )
    return definitions
