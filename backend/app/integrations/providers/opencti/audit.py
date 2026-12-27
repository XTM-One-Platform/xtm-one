"""OpenCTI activity / history audit query tool (read-only).

Queries the platform audit indices via ``audits`` / ``auditsNumber`` /
``auditsDistribution`` (``src/resolvers/log.js``), which need one of
SETTINGS_SETACCESSES / SETTINGS_SECURITYACTIVITY / VIRTUAL_ORGANIZATION_ADMIN
whatever the stream.
Two streams, each with its own capability on top:

* ``History``  - knowledge / entity change history (KNOWLEDGE capability)
* ``Activity`` - security activity audit (SETTINGS_SECURITYACTIVITY)

For entity-scoped change history, use ``get_opencti_entity_history`` instead.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Final

from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

from ._common import _client, _edges, _graphql

logger = logging.getLogger(__name__)

_SOURCE = "integration:opencti"


def _normalize_stream(stream: str | None) -> str:
    """The audit type a ``query_opencti_activity`` call sends as ``types``."""
    value = (stream or "History").strip()
    if value.lower() in ("history", "knowledge"):
        return "History"
    if value.lower() in ("activity", "security"):
        return "Activity"
    return value


def _normalize_mode(mode: str | None) -> str:
    return (mode or "list").strip().lower()


#: The outcomes the tools report. OpenCTI writes only ``success`` and ``error`` in
#: ``event_status``; an authorization denial (403 FORBIDDEN_ACCESS) is written with
#: ``event_scope`` ``unauthorized`` and ``event_status`` ``error``, and is never a
#: platform error.
EVENT_STATUSES = ("success", "error", "unauthorized")

#: The entries one page of a list reads, and the pages a list by outcome reads at most.
_PAGE_SIZE: Final = 200
_MAX_PAGES: Final = 10

#: ``event_status`` is not filterable in OpenCTI (enforced from 7.261215.0), so a count
#: by status reads the distribution of the field.
STATUS_DISTRIBUTION_QUERY: Final = (
    "query AuditsStatusDistribution($types: [String], $startDate: DateTime, $endDate: DateTime,"
    " $filters: FilterGroup, $search: String) {"
    ' auditsDistribution(field: "event_status", operation: count, types: $types, startDate: $startDate,'
    " endDate: $endDate, filters: $filters, search: $search) { label value } }"
)


def _normalize_event_status(event_status: str | None) -> str:
    return (event_status or "").strip().lower()


def outcome_filters(status: str, group: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """*group* narrowed to what OpenCTI can filter of the outcome *status*: denials only, or none of them."""
    if status not in ("error", "unauthorized"):
        return group
    operator = "eq" if status == "unauthorized" else "not_eq"
    return {
        "mode": "and",
        "filters": [{"key": ["event_scope"], "values": ["unauthorized"], "operator": operator}],
        "filterGroups": [group] if group else [],
    }


def status_count(distribution: Any, status: str) -> int:
    """The entries of *status* in an ``event_status`` distribution.

    OpenCTI capitalizes the labels, and counts under ``Unknown`` the entries stored
    without a status (knowledge history), which it reads as ``success`` everywhere else.
    """
    labels = {"success", "unknown"} if status == "success" else {status}
    rows = [row for row in (distribution or []) if isinstance(row, dict)]
    return sum(int(row.get("value") or 0) for row in rows if str(row.get("label") or "").lower() in labels)


def entry_outcome(node: dict[str, Any]) -> str:
    """The outcome of an audit entry: ``unauthorized`` for a denial, else its ``event_status``."""
    if str(node.get("event_scope") or "").lower() == "unauthorized":
        return "unauthorized"
    return node.get("event_status") or "unknown"


def register(base_url: str, headers: dict[str, str], executor: CallableToolExecutor) -> list[ToolDefinition]:
    async def _gql(query: str, variables: dict | None = None) -> tuple[dict, str | None]:
        async with _client(headers, timeout=30) as client:
            return await _graphql(client, base_url, headers, query, variables)

    async def query_opencti_activity(
        stream: str = "History",
        mode: str = "list",
        search: str = "",
        filters: str = "",
        start_date: str = "",
        end_date: str = "",
        limit: int = 50,
        event_status: str = "",
    ) -> str:
        stream = _normalize_stream(stream)
        mode = _normalize_mode(mode)
        status = _normalize_event_status(event_status)
        if status and status not in EVENT_STATUSES:
            return f"event_status must be one of {', '.join(EVENT_STATUSES)}, not {event_status!r}."

        # Parse the optional FilterGroup JSON string.
        base_filters: dict | None = None
        if filters:
            try:
                parsed = json.loads(filters)
            except ValueError as exc:
                return f"filters must be a valid JSON string (FilterGroup): {exc}"
            if not isinstance(parsed, dict):
                return (
                    "filters must be a FilterGroup object - a JSON object with "
                    "'mode', 'filters', and 'filterGroups' - not a bare array or "
                    "scalar."
                )
            # Normalize list fields defensively: a caller-supplied FilterGroup may
            # carry null or non-list 'filters'/'filterGroups'. Done here at parse
            # time so BOTH the list path (via _with_dates) and the count path
            # (which forwards base_filters straight to GraphQL) send a well-formed
            # FilterGroup the API will accept.
            if not isinstance(parsed.get("filters"), list):
                parsed["filters"] = []
            if not isinstance(parsed.get("filterGroups"), list):
                parsed["filterGroups"] = []
            parsed.setdefault("mode", "and")
            base_filters = parsed

        base_filters = outcome_filters(status, base_filters)

        def _with_dates() -> dict | None:
            date_filters: list[dict] = []
            if start_date:
                date_filters.append({"key": "timestamp", "values": [start_date], "operator": "gte"})
            if end_date:
                date_filters.append({"key": "timestamp", "values": [end_date], "operator": "lte"})

            # base_filters is already a normalized FilterGroup (see parse step).
            caller_group: dict | None = base_filters

            if caller_group and date_filters:
                # Wrap the caller's group and the date predicates in an outer AND
                # so the date range always NARROWS the result set. Appending the
                # dates into the caller's own group would join its mode — for an
                # 'or' group that would broaden the query instead of constraining
                # it to the requested range.
                return {
                    "mode": "and",
                    "filters": date_filters,
                    "filterGroups": [caller_group],
                }
            if date_filters:
                return {"mode": "and", "filters": date_filters, "filterGroups": []}
            if caller_group and (caller_group["filters"] or caller_group["filterGroups"]):
                return caller_group
            return None

        if mode == "count" and status in ("success", "error"):
            data, err = await _gql(
                STATUS_DISTRIBUTION_QUERY,
                {
                    "types": [stream],
                    "startDate": start_date or None,
                    "endDate": end_date or None,
                    "filters": base_filters,
                    "search": search or None,
                },
            )
            if err:
                return err
            count = status_count(data.get("auditsDistribution"), status)
            return f"{stream} audit count: {count} in period (outcome {status})."

        if mode == "count":
            query = (
                "query AuditsNumber($types: [String], $startDate: DateTime,"
                " $endDate: DateTime, $filters: FilterGroup, $search: String) {"
                "  auditsNumber(types: $types, startDate: $startDate,"
                "    endDate: $endDate, filters: $filters, search: $search)"
                "    { count total } }"
            )
            data, err = await _gql(
                query,
                {
                    "types": [stream],
                    "startDate": start_date or None,
                    "endDate": end_date or None,
                    "filters": base_filters,
                    "search": search or None,
                },
            )
            if err:
                return err
            num = data.get("auditsNumber") or {}
            return f"{stream} audit count: {num.get('count')} in period (total {num.get('total')})."

        query = (
            "query Audits($first: Int, $after: ID, $types: [String!], $filters: FilterGroup,"
            " $search: String, $orderBy: LogsOrdering, $orderMode: OrderingMode) {"
            "  audits(first: $first, after: $after, types: $types, filters: $filters,"
            "    search: $search, orderBy: $orderBy, orderMode: $orderMode) {"
            "    edges { node { id event_type event_scope event_status timestamp"
            "      user { name } context_data { entity_name entity_type message } } }"
            "    pageInfo { hasNextPage endCursor } }"
            "}"
        )
        wanted = min(max(limit, 1), _PAGE_SIZE)
        # The status is matched on the entries read, so a list by status reads page after page.
        matched_here = status in ("success", "error")
        nodes: list[dict[str, Any]] = []
        read = 0
        cursor: str | None = None
        for _ in range(_MAX_PAGES if matched_here else 1):
            data, err = await _gql(
                query,
                {
                    "first": _PAGE_SIZE if matched_here else wanted,
                    "after": cursor,
                    "types": [stream],
                    "filters": _with_dates(),
                    "search": search or None,
                    "orderBy": "timestamp",
                    "orderMode": "desc",
                },
            )
            if err:
                return err
            page = _edges(data, "audits")
            read += len(page)
            nodes.extend(n for n in page if not matched_here or entry_outcome(n) == status)
            page_info = (data.get("audits") or {}).get("pageInfo") or {}
            cursor = page_info.get("endCursor") if page_info.get("hasNextPage") else None
            if cursor is None or len(nodes) >= wanted:
                break
        cut = ""
        if len(nodes) > wanted or (cursor and len(nodes) == wanted):
            cut = f"Cut at the newest {wanted} entries: older ones may match. Narrow the dates, or use mode='count'."
        elif cursor:
            cut = (
                f"Read cut: only the newest {read} entries of the period were checked, older ones may match."
                " Narrow the dates, or use mode='count'."
            )
        nodes = nodes[:wanted]
        if not nodes:
            return cut or f"No {stream} audit entries found for the given criteria."
        tally: dict[str, int] = {}
        for n in nodes:
            key = entry_outcome(n)
            tally[key] = tally.get(key, 0) + 1
        by_outcome = ", ".join(f"{name} {count}" for name, count in sorted(tally.items()))
        lines = [f"{stream} audit entries ({len(nodes)}; by outcome: {by_outcome}):"]
        if cut:
            lines.append(cut)
        for n in nodes:
            ts = n.get("timestamp", "?")
            user = (n.get("user") or {}).get("name", "system")
            action = n.get("event_type", "?")
            if n.get("event_scope"):
                action += f"/{n['event_scope']}"
            ctx = n.get("context_data") or {}
            msg = ctx.get("message") or ""
            target = ctx.get("entity_name") or ""
            line = f"- [{ts}] {user} {action} [{entry_outcome(n)}]"
            if target:
                line += f" on '{target}'"
            if msg:
                line += f": {msg}"
            lines.append(line)
        return "\n".join(lines)

    executor.register("query_opencti_activity", query_opencti_activity)

    return [
        ToolDefinition(
            name="query_opencti_activity",
            effects=Effects.READ,
            description=(
                "Query the OpenCTI platform audit log (read-only). stream='History' "
                "(knowledge/entity change history) or stream='Activity' (security "
                "activity audit - logins, config changes, file ops; requires "
                "SETTINGS_SECURITYACTIVITY). mode='list' (default, recent entries) or "
                "mode='count' (number of entries in the period). Optional search, "
                "start_date/end_date (ISO 8601), and filters (JSON string of a "
                "FilterGroup, e.g. by user_id, event_type, or context_data.entity_type). "
                "For the change history of ONE specific entity, prefer "
                "get_opencti_entity_history."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "stream": {
                        "type": "string",
                        "enum": ["History", "Activity"],
                        "description": "Which audit stream to query.",
                        "default": "History",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["list", "count"],
                        "default": "list",
                    },
                    "search": {"type": "string", "description": "Full-text search across audit entries."},
                    "filters": {"type": "string", "description": "JSON string of a FilterGroup (advanced filtering)."},
                    "start_date": {"type": "string", "description": "ISO 8601 start of period (optional)."},
                    "end_date": {"type": "string", "description": "ISO 8601 end of period (optional)."},
                    "limit": {
                        "type": "integer",
                        "description": "Max entries for 'list' (default 50, max 200).",
                        "default": 50,
                    },
                    "event_status": {
                        "type": "string",
                        "enum": list(EVENT_STATUSES),
                        "description": "Only entries of this outcome; unauthorized is a 403 denial, not an error.",
                    },
                },
                "required": [],
            },
            source=_SOURCE,
        ),
    ]
