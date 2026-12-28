"""Notion database view tools: list, get, create, update, delete.

The Views API (``/v1/views``, API version 2025-09-03) manages the views of a
database the way the Notion UI does: table, board, list, calendar, timeline,
gallery, form, chart, map and dashboard, with their filter, sorts, quick
filters and type-specific ``configuration`` (group_by, sub_group_by, visible
properties, chart axes and aggregation, ...). ``create_database`` on create
adds a linked view of an existing data source to a page.

Two conveniences keep the agent's payloads short:

* a database id given where a data source id is expected is resolved to the
  database's primary data source (``NotionContext.resolve_data_source_id``);
* every ``property_id`` inside ``configuration_json`` may name the property
  instead: names of the view's data source are rewritten to their ids.
"""

from __future__ import annotations

import json
from typing import Any

from app.tools.base import ToolDefinition
from app.tools.effects import Effects

from ._common import (
    _BASE_URL,
    _PAGE_NOT_DATABASE_SENTINEL,
    _PROVIDER,
    _RESOLUTION_FAILED_SENTINEL,
    NotionContext,
    _parse_json_arg,
    _resolution_failed_error,
    logger,
)

VIEW_TYPES = (
    "table",
    "board",
    "list",
    "calendar",
    "timeline",
    "gallery",
    "form",
    "chart",
    "map",
    "dashboard",
)

_POSITIONS = ("start", "end", "after_view")

# The fields ``update_notion_view(clear=...)`` may reset to null.
_CLEARABLE = ("filter", "sorts", "quick_filters")

# Characters of a view's configuration a listing quotes.
_LIST_CONFIG_CHARS = 600

# Views a listing reads in detail (one GET each).
_LIST_MAX = 100


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _rewrite_property_names(node: Any, name_to_id: dict[str, str], ids: set[str]) -> list[str]:
    """Replace every ``property_id`` value that is a property NAME by its id, in place.

    Returns the names that are neither an id nor a name of the schema, so the
    caller can say which ones Notion will refuse.
    """
    unknown: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "property_id" and isinstance(value, str):
                if value in ids:
                    continue
                if value in name_to_id:
                    node[key] = name_to_id[value]
                elif value.lower() in name_to_id:
                    node[key] = name_to_id[value.lower()]
                else:
                    unknown.append(value)
            else:
                unknown += _rewrite_property_names(value, name_to_id, ids)
    elif isinstance(node, list):
        for item in node:
            unknown += _rewrite_property_names(item, name_to_id, ids)
    return unknown


def _view_line(view: dict[str, Any]) -> str:
    """One readable line per view, with its configuration as compact JSON."""
    parts = [
        f"• {view.get('name') or '(untitled)'} [{view.get('type', '?')}]",
        f"id: {view.get('id', '')}",
    ]
    if view.get("data_source_id"):
        parts.append(f"data_source: {view['data_source_id']}")
    if view.get("dashboard_view_id"):
        parts.append(f"in dashboard: {view['dashboard_view_id']}")
    line = " | ".join(parts)
    extras = []
    if view.get("filter"):
        extras.append(f"filter {_compact(view['filter'])}")
    if view.get("sorts"):
        extras.append(f"sorts {_compact(view['sorts'])}")
    if view.get("quick_filters"):
        extras.append(f"quick_filters {_compact(view['quick_filters'])}")
    if view.get("configuration"):
        extras.append(f"configuration {_compact(view['configuration'])}")
    if extras:
        text = "; ".join(extras)
        if len(text) > _LIST_CONFIG_CHARS:
            text = text[:_LIST_CONFIG_CHARS] + " … (get_notion_view reads it whole)"
        line += f"\n    {text}"
    if view.get("url"):
        line += f"\n    {view['url']}"
    return line


def register(ctx: NotionContext, executor: Any) -> list[ToolDefinition]:
    _client = ctx.client
    safe_request = ctx.request

    async def _resolve_ds(client: Any, some_id: str) -> tuple[str, str | None]:
        """A data source id from a data source OR database id, or an error string."""
        ds_id = await ctx.resolve_data_source_id(client, some_id)
        if ds_id == _PAGE_NOT_DATABASE_SENTINEL:
            return "", (
                f"Error: '{some_id}' is a Notion page, not a database or data source. "
                "A view is over a data source: pass the database id (or its data source id)."
            )
        if ds_id == _RESOLUTION_FAILED_SENTINEL:
            return "", _resolution_failed_error(some_id)
        return ds_id, None

    async def _name_map(client: Any, ds_id: str) -> tuple[dict[str, str], set[str], list[str]]:
        resp, err = await safe_request(
            client,
            "get",
            f"{_BASE_URL}/data_sources/{ds_id}",
            _PROVIDER,
            "read schema for view property names",
        )
        if err or resp is None:
            return {}, set(), []
        props = resp.json().get("properties") or {}
        name_to_id: dict[str, str] = {}
        ids: set[str] = set()
        for name, prop in props.items():
            pid = (prop or {}).get("id")
            if not pid:
                continue
            ids.add(pid)
            name_to_id[name] = pid
            name_to_id.setdefault(name.lower(), pid)
        return name_to_id, ids, list(props)

    async def _prepare_configuration(
        client: Any, configuration_json: Any, view_type: str, ds_id: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        config, err = _parse_json_arg(configuration_json, what="configuration_json", expected="object")
        if err:
            return None, err
        if config is None:
            return None, None
        if not isinstance(config, dict):
            return None, 'Error: configuration_json must be a JSON object, e.g. {"type": "board", "group_by": {...}}.'
        config.setdefault("type", view_type)
        if config["type"] != view_type:
            return None, (
                f"Error: configuration_json type '{config['type']}' does not match the view type '{view_type}'."
            )
        if ds_id:
            name_to_id, ids, names = await _name_map(client, ds_id)
            if ids:
                unknown = _rewrite_property_names(config, name_to_id, ids)
                if unknown:
                    return None, (
                        f"Error: unknown property {', '.join(repr(u) for u in unknown)} in configuration_json. "
                        f"Properties of the data source: {', '.join(names)[:800]}."
                    )
        return config, None

    def _view_bits(filter_json: Any, sorts_json: Any, quick_filters_json: Any) -> tuple[dict[str, Any], str | None]:
        body: dict[str, Any] = {}
        flt, err = _parse_json_arg(filter_json, what="filter_json", expected="object")
        if err:
            return {}, err
        if flt is not None:
            body["filter"] = flt
        sorts, err = _parse_json_arg(sorts_json, what="sorts_json", expected="array")
        if err:
            return {}, err
        if sorts is not None:
            if not isinstance(sorts, list):
                return (
                    {},
                    'Error: sorts_json must be a JSON array, e.g. [{"property": "Date", "direction": "descending"}].',
                )
            body["sorts"] = sorts
        quick, err = _parse_json_arg(quick_filters_json, what="quick_filters_json", expected="object")
        if err:
            return {}, err
        if quick is not None:
            if not isinstance(quick, dict):
                return {}, 'Error: quick_filters_json must be a JSON object keyed by property, e.g. {"Status": {}}.'
            body["quick_filters"] = quick
        return body, None

    async def list_notion_views(database_id: str = "", data_source_id: str = "", count: int = 50) -> str:
        """List a database's views (or every view over a data source), each read in full."""
        if bool(database_id) == bool(data_source_id):
            return "Error: pass exactly one of database_id or data_source_id."
        count = max(1, min(int(count or 50), _LIST_MAX))
        params: dict[str, str] = {"page_size": str(min(count, 100))}
        if database_id:
            params["database_id"] = database_id
        else:
            params["data_source_id"] = data_source_id
        async with _client() as client:
            resp, err = await safe_request(client, "get", f"{_BASE_URL}/views", _PROVIDER, "list views", params=params)
            if err:
                return err
            data = resp.json()
            refs = [r.get("id") for r in data.get("results", []) if isinstance(r, dict) and r.get("id")][:count]
            lines: list[str] = []
            for view_id in refs:
                vresp, verr = await safe_request(
                    client, "get", f"{_BASE_URL}/views/{view_id}", _PROVIDER, "retrieve view"
                )
                if verr:
                    lines.append(f"• id: {view_id} (not readable: {verr})")
                    continue
                lines.append(_view_line(vresp.json()))
        scope = f"database {database_id}" if database_id else f"data source {data_source_id}"
        if not lines:
            return f"No view readable for {scope}."
        more = " (more exist: raise count)" if data.get("has_more") else ""
        return f"{len(lines)} view(s) of {scope}{more}:\n" + "\n".join(lines)

    async def get_notion_view(view_id: str) -> str:
        """Read one view whole: filter, sorts, quick filters and configuration."""
        async with _client() as client:
            resp, err = await safe_request(client, "get", f"{_BASE_URL}/views/{view_id}", _PROVIDER, "retrieve view")
        if err:
            return err
        view = resp.json()
        keep = {
            k: view.get(k)
            for k in (
                "id",
                "name",
                "type",
                "url",
                "parent",
                "data_source_id",
                "dashboard_view_id",
                "filter",
                "sorts",
                "quick_filters",
                "configuration",
            )
            if view.get(k) is not None
        }
        return json.dumps(keep, ensure_ascii=False, indent=1)

    async def create_notion_view(
        name: str,
        type: str,
        database_id: str = "",
        data_source_id: str = "",
        page_id: str = "",
        dashboard_view_id: str = "",
        after_block_id: str = "",
        position: str = "",
        after_view_id: str = "",
        filter_json: str = "",
        sorts_json: str = "",
        quick_filters_json: str = "",
        configuration_json: str = "",
        show_data_source_title: bool = True,
    ) -> str:
        """Create a view on a database, in a dashboard, or as a linked database on a page."""
        view_type = (type or "").strip().lower()
        if view_type not in VIEW_TYPES:
            return f"Error: type must be one of {', '.join(VIEW_TYPES)}."
        targets = [t for t in (database_id, page_id, dashboard_view_id) if t]
        if len(targets) != 1:
            return (
                "Error: pass exactly one target: database_id (a view tab of that database), "
                "page_id (a linked database view on that page) or dashboard_view_id (a widget of that dashboard)."
            )
        if position and position not in _POSITIONS:
            return f"Error: position must be one of {', '.join(_POSITIONS)}."
        if (position or after_view_id) and not database_id:
            return "Error: position / after_view_id only apply to a view created with database_id."
        if position == "after_view" and not after_view_id:
            return "Error: position 'after_view' needs after_view_id."
        if after_block_id and not page_id:
            return "Error: after_block_id only applies to a linked view created with page_id."
        source = data_source_id or database_id
        if not source and view_type != "dashboard":
            return "Error: pass data_source_id (or a database id in it): the database whose rows the view shows."
        bits, err = _view_bits(filter_json, sorts_json, quick_filters_json)
        if err:
            return err
        logger.info("create_notion_view: name=%r type=%s target=%s", name, view_type, targets[0])
        async with _client() as client:
            ds_id = ""
            if source:
                ds_id, err = await _resolve_ds(client, source)
                if err:
                    return err
            config, err = await _prepare_configuration(client, configuration_json, view_type, ds_id)
            if err:
                return err
            body: dict[str, Any] = {"name": name, "type": view_type, **bits}
            if ds_id:
                body["data_source_id"] = ds_id
            if config is not None:
                body["configuration"] = config
            if database_id:
                body["database_id"] = database_id
                if after_view_id:
                    body["position"] = {"type": "after_view", "view_id": after_view_id}
                elif position:
                    body["position"] = {"type": position}
            elif dashboard_view_id:
                body["view_id"] = dashboard_view_id
            else:
                create_db: dict[str, Any] = {
                    "parent": {"type": "page_id", "page_id": page_id},
                    "show_data_source_title": bool(show_data_source_title),
                }
                if after_block_id:
                    create_db["position"] = {"type": "after_block", "block_id": after_block_id}
                body["create_database"] = create_db
            resp, err = await safe_request(client, "post", f"{_BASE_URL}/views", _PROVIDER, "create view", json=body)
        if err:
            logger.warning("create_notion_view: error: %s", err)
            return err
        view = resp.json()
        where = (
            f"database {database_id}"
            if database_id
            else (f"dashboard {dashboard_view_id}" if dashboard_view_id else f"page {page_id} (linked view)")
        )
        out = f"View created on {where}: {view.get('name', name)} [{view.get('type', view_type)}] (ID: {view.get('id', '')})"
        if view.get("url"):
            out += f" {view['url']}"
        parent = view.get("parent") or {}
        if page_id and parent.get("database_id"):
            out += f"\nLinked database block: {parent['database_id']}"
        return out

    async def update_notion_view(
        view_id: str,
        name: str = "",
        filter_json: str = "",
        sorts_json: str = "",
        quick_filters_json: str = "",
        configuration_json: str = "",
        clear: str = "",
    ) -> str:
        """Change a view's name, filter, sorts, quick filters or configuration."""
        clears = [c.strip() for c in (clear or "").split(",") if c.strip()]
        bad = [c for c in clears if c not in _CLEARABLE]
        if bad:
            return f"Error: clear accepts {', '.join(_CLEARABLE)} (comma-separated); got {', '.join(bad)}."
        bits, err = _view_bits(filter_json, sorts_json, quick_filters_json)
        if err:
            return err
        overlap = [c for c in clears if c in bits]
        if overlap:
            return f"Error: {', '.join(overlap)} is both set and cleared."
        body: dict[str, Any] = {**bits, **dict.fromkeys(clears)}
        if name:
            body["name"] = name
        if not body and not configuration_json:
            return "Error: nothing to update: pass name, filter_json, sorts_json, quick_filters_json, configuration_json or clear."
        async with _client() as client:
            if configuration_json:
                vresp, verr = await safe_request(
                    client, "get", f"{_BASE_URL}/views/{view_id}", _PROVIDER, "retrieve view"
                )
                if verr:
                    return verr
                current = vresp.json()
                config, err = await _prepare_configuration(
                    client, configuration_json, current.get("type", ""), current.get("data_source_id") or ""
                )
                if err:
                    return err
                if config is not None:
                    body["configuration"] = config
            resp, err = await safe_request(
                client, "patch", f"{_BASE_URL}/views/{view_id}", _PROVIDER, "update view", json=body
            )
        if err:
            logger.warning("update_notion_view: error: %s", err)
            return err
        view = resp.json()
        return f"View {view.get('id', view_id)} updated ({', '.join(sorted(body))}): {view.get('name', '')} [{view.get('type', '')}]"

    async def delete_notion_view(view_id: str) -> str:
        """Delete a view (a database keeps at least one view)."""
        async with _client() as client:
            resp, err = await safe_request(client, "delete", f"{_BASE_URL}/views/{view_id}", _PROVIDER, "delete view")
        if err:
            return err
        view = resp.json() if resp is not None else {}
        return f"View {view.get('id', view_id)} deleted."

    executor.register("list_notion_views", list_notion_views)
    executor.register("get_notion_view", get_notion_view)
    executor.register("create_notion_view", create_notion_view)
    executor.register("update_notion_view", update_notion_view)
    executor.register("delete_notion_view", delete_notion_view)

    json_object = {"type": "string", "default": ""}
    return [
        ToolDefinition(
            name="list_notion_views",
            effects=Effects.READ,
            priority=1,
            description=(
                "List the views of a Notion database (database_id), or every view over a data source "
                "(data_source_id, linked views on other pages included), each with its type, filter, "
                "sorts and configuration (group_by, chart axes...)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "database_id": {"type": "string", "default": "", "description": "Database whose view tabs to list"},
                    "data_source_id": {
                        "type": "string",
                        "default": "",
                        "description": "Or: data source whose views to list",
                    },
                    "count": {"type": "integer", "default": 50, "description": "Max views (max 100)"},
                },
                "required": [],
            },
            source="integration:notion",
        ),
        ToolDefinition(
            name="get_notion_view",
            effects=Effects.READ,
            answers_data=True,
            priority=2,
            description="Read one Notion view whole as JSON: type, data source, filter, sorts, quick filters, configuration.",
            input_schema={
                "type": "object",
                "properties": {"view_id": {"type": "string", "description": "View ID"}},
                "required": ["view_id"],
            },
            source="integration:notion",
        ),
        ToolDefinition(
            name="create_notion_view",
            effects=Effects.ADDS,
            priority=1,
            description=(
                "Create a Notion view: a tab of a database (database_id), a linked database view on a page "
                "(page_id, optional after_block_id), or a dashboard widget (dashboard_view_id). "
                "configuration_json is the type-specific setup; any property_id may be a property name. "
                'Board: {"group_by": {"type": "select", "property_id": "Status", "sort": {"type": "manual"}}}. '
                'Chart: {"chart_type": "column", "x_axis": {"type": "date", "property_id": "Date", "group_by": "week", '
                '"sort": {"type": "ascending"}}, "y_axis": {"aggregator": "sum", "property_id": "Amount"}} '
                "(chart_type column|bar|line|donut|number). Table/list/gallery: "
                '{"properties": [{"property_id": "Name", "visible": true}]}, sub_group_by on board/table.'
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "View name (tab label)"},
                    "type": {"type": "string", "enum": list(VIEW_TYPES), "description": "View layout"},
                    "database_id": {"type": "string", "default": "", "description": "Database to add the view tab to"},
                    "data_source_id": {
                        "type": "string",
                        "default": "",
                        "description": "Data source shown (a database id is resolved); defaults to database_id's",
                    },
                    "page_id": {
                        "type": "string",
                        "default": "",
                        "description": "Page to add a linked database view to",
                    },
                    "dashboard_view_id": {
                        "type": "string",
                        "default": "",
                        "description": "Dashboard view to add a widget to",
                    },
                    "after_block_id": {
                        "type": "string",
                        "default": "",
                        "description": "With page_id: place after this block",
                    },
                    "position": {
                        "type": "string",
                        "default": "",
                        "description": "With database_id: start, end or after_view",
                    },
                    "after_view_id": {
                        "type": "string",
                        "default": "",
                        "description": "With database_id: place after this view tab",
                    },
                    "filter_json": {**json_object, "description": "Filter, same shape as query_notion_database"},
                    "sorts_json": {**json_object, "description": "Sorts array, same shape as query_notion_database"},
                    "quick_filters_json": {**json_object, "description": 'Filter bar pills, e.g. {"Status": {}}'},
                    "configuration_json": {**json_object, "description": "Type-specific configuration (see above)"},
                    "show_data_source_title": {
                        "type": "boolean",
                        "default": True,
                        "description": "With page_id: show the source title above the linked view",
                    },
                },
                "required": ["name", "type"],
            },
            source="integration:notion",
        ),
        ToolDefinition(
            name="update_notion_view",
            effects=Effects.CHANGES,
            priority=1,
            description=(
                "Change a Notion view: name, filter, sorts, quick filters (a key set to null removes that pill) "
                "or configuration (shallow merge: only the fields given change, null clears one; property_id may "
                "be a name). clear resets filter, sorts or quick_filters. The view type cannot change."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "view_id": {"type": "string", "description": "View ID"},
                    "name": {"type": "string", "default": "", "description": "New name"},
                    "filter_json": {**json_object, "description": "New filter"},
                    "sorts_json": {**json_object, "description": "New sorts array"},
                    "quick_filters_json": {**json_object, "description": "Quick filters to add, change or null"},
                    "configuration_json": {**json_object, "description": "Configuration fields to change"},
                    "clear": {
                        "type": "string",
                        "default": "",
                        "description": "Comma list of filter, sorts, quick_filters",
                    },
                },
                "required": ["view_id"],
            },
            source="integration:notion",
        ),
        ToolDefinition(
            name="delete_notion_view",
            effects=Effects.DELETES,
            priority=2,
            description="Delete a Notion view. A database keeps at least one view: deleting its last one is refused.",
            input_schema={
                "type": "object",
                "properties": {"view_id": {"type": "string", "description": "View ID"}},
                "required": ["view_id"],
            },
            source="integration:notion",
        ),
    ]
