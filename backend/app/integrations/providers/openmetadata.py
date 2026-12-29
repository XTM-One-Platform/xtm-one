# SPDX-License-Identifier: Apache-2.0

"""OpenMetadata integration — read-only data catalog.

API docs: https://docs.open-metadata.org/swagger.html
Auth: bot or personal access token (``Authorization: Bearer``)
Base URL: configured per instance (e.g. https://openmetadata.company.com)

Endpoints used:
  - /api/v1/search/query — find tables and other assets, by words or by tag
  - /api/v1/tables, /api/v1/databaseSchemas — browse schemas and tables
  - /api/v1/tables/name/{fqn} — one table, its columns and its model SQL
  - /api/v1/lineage/table/name/{fqn} — upstream and downstream entities
  - /api/v1/dataQuality/testCases — quality checks of a table

The tools answer with metadata only. Sample data, column profiles and saved
queries can hold data values, which the catalog token may read whoever asks:
they are never requested, and every answer is built field by field so a richer
response cannot leak them.
"""

from __future__ import annotations

from collections import deque
from typing import Any
from urllib.parse import quote

import httpx

from app.core.egress import egress_client
from app.integrations.http import parse_compound_token, safe_request
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

_PROVIDER = "OpenMetadata"
_TIMEOUT = 30
_MAX_RESULTS = 25
_MAX_LISTED = 200
_MAX_WORDS = 6
# OpenMetadata refuses a lineage depth above 3 in one request.
_API_DEPTH = 3
_MAX_DEPTH = 6
_MAX_LINEAGE_CALLS = 25
_MAX_DETAILED = 30
_MAX_MODELS = 10
_MAX_COLUMNS = 200
_MAX_DESCRIPTION = 500
_MAX_SQL = 20_000
_MAX_CHAIN_SQL = 6_000
# Never add "sampleData", "tableProfile", "profile" or "tableQueries" here.
_TABLE_FIELDS = "columns,tags,owners,domains,dataModel,certification"
_SENSITIVE_TAG = "PII.Sensitive"


def _clip(text: Any, limit: int = _MAX_DESCRIPTION) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[:limit] + "…"


def _names(refs: Any) -> str:
    return ", ".join(str(r.get("displayName") or r.get("name")) for r in refs or [] if isinstance(r, dict))


def _tag_names(entity: dict) -> list[str]:
    return [str(t["tagFQN"]) for t in entity.get("tags") or [] if t.get("tagFQN")]


def _classification(entity: dict) -> str:
    """Tier (criticality) and sensitivity, always said, even when not set."""
    tags = _tag_names(entity)
    tier = next((t.split(".", 1)[1] for t in tags if t.startswith("Tier.")), "not set")
    sensitive = sorted({t for t in tags if t.startswith(("PII.", "PersonalData."))})
    for column in entity.get("columns") or []:
        sensitive += [t for t in _tag_names(column) if t.startswith(("PII.", "PersonalData.")) and t not in sensitive]
    return f"Tier: {tier} | Sensitivity: {', '.join(sensitive) or 'not classified'}"


def _facts(entity: dict) -> list[str]:
    """How an entity is classified and who answers for it."""
    certification = ((entity.get("certification") or {}).get("tagLabel") or {}).get("tagFQN")
    other = [t for t in _tag_names(entity) if not t.startswith(("Tier.", "PII.", "PersonalData."))]
    pairs = (
        ("Owners", _names(entity.get("owners"))),
        ("Domains", _names(entity.get("domains"))),
        ("Certification", certification),
        ("Tags", ", ".join(other)),
    )
    return [_classification(entity), *(f"{label}: {value}" for label, value in pairs if value)]


def _schema_of(fqn: str) -> str:
    parts = fqn.split(".")
    return parts[-2] if len(parts) >= 4 else ""


def _model_sql(table: dict) -> str:
    model = table.get("dataModel") or {}
    return str(model.get("rawSql") or model.get("sql") or "")


def _walk(data: dict, direction: str) -> list[tuple[str, int]]:
    """(node id, hops) reached from the root, upstream or downstream."""
    root = (data.get("entity") or {}).get("id")
    upstream = direction == "upstream"
    neighbours: dict[str, list[str]] = {}
    for edge in data.get(f"{direction}Edges") or []:
        source, target = edge.get("fromEntity"), edge.get("toEntity")
        if upstream:
            source, target = target, source
        neighbours.setdefault(source, []).append(target)
    seen = {root: 0}
    queue = deque([root])
    while queue:
        node = queue.popleft()
        for following in neighbours.get(node, []):
            if following and following not in seen:
                seen[following] = seen[node] + 1
                queue.append(following)
    return sorted(((n, d) for n, d in seen.items() if n != root), key=lambda x: x[1])


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Build OpenMetadata integration tools.

    ``token`` is ``base_url||access_token``.
    """
    base_url, api_token = parse_compound_token(token, 2, greedy_last=True)

    async def _get(path: str, action: str, params: dict) -> tuple[dict | None, str | None]:
        if not base_url or not api_token:
            return None, "Error: OpenMetadata needs a base URL and an access token."
        async with egress_client(timeout=_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                "get",
                f"{base_url.rstrip('/')}/api/v1/{path}",
                _PROVIDER,
                action,
                params=params,
                headers={"Authorization": f"Bearer {api_token}", "Accept": "application/json"},
            )
        if err:
            return None, err
        try:
            return resp.json(), None
        except (ValueError, httpx.DecodingError):
            return None, f"Error: OpenMetadata returned an unreadable answer to {action}."

    async def _table(fqn: str, fields: str) -> tuple[dict | None, str | None]:
        return await _get(f"tables/name/{quote(fqn, safe='')}", "read table", {"fields": fields})

    async def _search(query: str, index: str, size: int, **params: Any) -> tuple[list[dict], int, str | None]:
        data, err = await _get("search/query", "search", {"q": query, "index": index, "size": size, **params})
        if err:
            return [], 0, err
        found = data.get("hits") or {}
        sources = [hit.get("_source") or {} for hit in found.get("hits") or []]
        return sources, (found.get("total") or {}).get("value", len(sources)), None

    async def _search_words(query: str, index: str, size: int) -> tuple[list[dict], int, str, str | None]:
        """The catalog matches the words together: try them one by one when that finds nothing."""
        found, total, err = await _search(query, index, size)
        words = query.split()
        if err or found or len(words) < 2:
            return found, total, "", err
        entities: dict[str, dict] = {}
        matches: dict[str, int] = {}
        for word in words[:_MAX_WORDS]:
            partial, _total, err = await _search(word, index, size)
            if err:
                return [], 0, "", err
            for entity in partial:
                key = str(entity.get("fullyQualifiedName"))
                entities.setdefault(key, entity)
                matches[key] = matches.get(key, 0) + 1
        ranked = sorted(entities, key=lambda key: -matches[key])[:size]
        note = "Nothing matches all the words together; these match some of them.\n" if ranked else ""
        return [entities[key] for key in ranked], len(ranked), note, None

    def _entry(entity: dict) -> str:
        lines = [f"**{entity.get('fullyQualifiedName')}**"]
        if entity.get("description"):
            lines.append(_clip(entity["description"]))
        lines.extend(_facts(entity))
        return "\n".join(lines)

    def _nothing(query: str) -> str:
        return (
            f"Nothing found for '{query}'. This does not prove the data is absent: "
            "a poor description can hide it. Try other words, or list the schemas and their tables."
        )

    async def search_openmetadata_tables(query: str, limit: int = 10) -> str:
        """Search the catalog for tables."""
        size = max(1, min(int(limit), _MAX_RESULTS))
        tables, total, note, err = await _search_words(query, "table_search_index", size)
        if err:
            return err
        if not tables:
            return _nothing(query)
        return f"{note}Found {total} tables, showing {len(tables)}:\n\n" + "\n\n".join(map(_entry, tables))

    async def search_openmetadata_assets(query: str, limit: int = 10) -> str:
        """Search every kind of asset."""
        size = max(1, min(int(limit), _MAX_RESULTS))
        assets, total, note, err = await _search_words(query, "dataAsset", size)
        if err:
            return err
        if not assets:
            return _nothing(query)
        lines = [f"{note}Found {total} assets, showing {len(assets)}:"]
        for asset in assets:
            name = asset.get("displayName") or asset.get("name")
            lines.append(
                f"- [{asset.get('entityType')}] {name} — {asset.get('fullyQualifiedName')}"
                + (f": {_clip(asset['description'], 200)}" if asset.get("description") else "")
            )
        return "\n".join(lines)

    async def list_openmetadata_sensitive_tables(tag: str = _SENSITIVE_TAG, limit: int = 100) -> str:
        """Tables carrying a classification tag, on the table or on a column."""
        size = max(1, min(int(limit), _MAX_LISTED))
        wanted = tag.replace("\\", "").replace('"', "")
        clauses = ",".join(f'{{"term":{{"{field}":"{wanted}"}}}}' for field in ("tags.tagFQN", "columns.tags.tagFQN"))
        tables, total, err = await _search(
            "*",
            "table_search_index",
            size,
            query_filter=f'{{"query":{{"bool":{{"should":[{clauses}],"minimum_should_match":1}}}}}}',
        )
        if err:
            return err
        caveat = "Only what is tagged appears: an untagged table may still hold personal data."
        if not tables:
            return f"No table is tagged {wanted}. {caveat}"
        lines = [f"{total} tables tagged {wanted}, showing {len(tables)}. {caveat}"]
        for table in tables:
            columns = [c.get("name") for c in table.get("columns") or [] if wanted in _tag_names(c)]
            lines.append(
                f"- {table.get('fullyQualifiedName')} — {_classification(table)}"
                + (f" | tagged columns: {', '.join(map(str, columns))}" if columns else "")
                + (f" | owners: {_names(table.get('owners'))}" if table.get("owners") else "")
            )
        return "\n".join(lines)

    async def list_openmetadata_schemas() -> str:
        """Every database schema of the catalog."""
        data, err = await _get("databaseSchemas", "list schemas", {"limit": _MAX_LISTED})
        if err:
            return err
        schemas = data.get("data") or []
        if not schemas:
            return "The catalog holds no database schema."
        lines = [f"{len(schemas)} schemas:"]
        for schema in schemas:
            lines.append(
                f"- {schema.get('fullyQualifiedName')}"
                + (f": {_clip(schema['description'], 200)}" if schema.get("description") else "")
            )
        return "\n".join(lines)

    async def list_openmetadata_tables(schema_fqn: str, limit: int = 100) -> str:
        """The tables of one schema."""
        size = max(1, min(int(limit), _MAX_LISTED))
        data, err = await _get(
            "tables", "list tables", {"databaseSchema": schema_fqn, "limit": size, "fields": "tags,columns"}
        )
        if err:
            return err
        tables = data.get("data") or []
        total = (data.get("paging") or {}).get("total", len(tables))
        lines = [f"{total} tables in {schema_fqn}, showing {len(tables)}:"]
        for table in tables:
            lines.append(
                f"- {table.get('fullyQualifiedName')} — {_classification(table)}"
                + (f": {_clip(table['description'], 150)}" if table.get("description") else "")
            )
        return "\n".join(lines)

    async def get_openmetadata_table(table_fqn: str, include_sql: bool = False) -> str:
        """Describe one table."""
        table, err = await _table(table_fqn, _TABLE_FIELDS)
        if err:
            return err
        lines = [f"**{table.get('fullyQualifiedName')}**"]
        if table.get("description"):
            lines.append(_clip(table["description"], 2000))
        lines.extend(_facts(table))
        columns = table.get("columns") or []
        lines.append(f"\nColumns ({len(columns)}):")
        for column in columns[:_MAX_COLUMNS]:
            tags = ", ".join(_tag_names(column))
            lines.append(
                f"- {column.get('name')} ({column.get('dataType')})"
                + (f" [{tags}]" if tags else "")
                + (f": {_clip(column['description'])}" if column.get("description") else "")
            )
        if len(columns) > _MAX_COLUMNS:
            lines.append(f"- … {len(columns) - _MAX_COLUMNS} more columns")
        if not include_sql and _model_sql(table):
            lines.append(
                "\nThe SQL that computes this table is recorded: call again with include_sql=true "
                "before saying how it is computed."
            )
        if include_sql:
            sql = _model_sql(table)
            if not sql:
                lines.append("\nNo model SQL is recorded for this table.")
            else:
                cut = " (truncated)" if len(sql) > _MAX_SQL else ""
                lines.append(f"\nSQL that builds it{cut}:\n```sql\n{sql[:_MAX_SQL]}\n```")
        return "\n".join(lines)

    async def _lineage(fqn: str, up: int, down: int) -> tuple[dict | None, str | None]:
        """Lineage past the API depth limit: tables at the edge of an answer are expanded again."""

        async def _read(name: str, above: int, below: int) -> tuple[dict | None, str | None]:
            return await _get(
                f"lineage/table/name/{quote(name, safe='')}",
                "read lineage",
                {"upstreamDepth": min(above, _API_DEPTH), "downstreamDepth": min(below, _API_DEPTH)},
            )

        data, err = await _read(fqn, up, down)
        if err:
            return None, err
        nodes = {n.get("id"): n for n in data.get("nodes") or []}
        edges = {
            key: {(e.get("fromEntity"), e.get("toEntity")): e for e in data.get(key) or []}
            for key in ("upstreamEdges", "downstreamEdges")
        }
        merged = {"entity": data.get("entity") or {}, "truncated": False}
        calls = 1
        for direction, wanted in (("upstream", up), ("downstream", down)):
            expanded: set[str] = set()
            while True:
                view = {**merged, **{key: list(value.values()) for key, value in edges.items()}}
                frontier = [
                    (node_id, hops)
                    for node_id, hops in _walk(view, direction)
                    if hops % _API_DEPTH == 0
                    and hops < wanted
                    and node_id not in expanded
                    and (nodes.get(node_id) or {}).get("type") == "table"
                ]
                if not frontier:
                    break
                if calls >= _MAX_LINEAGE_CALLS:
                    merged["truncated"] = True
                    break
                node_id, hops = frontier[0]
                expanded.add(node_id)
                rest = wanted - hops
                part, err = await _read(
                    str(nodes[node_id].get("fullyQualifiedName")),
                    rest if direction == "upstream" else 0,
                    rest if direction == "downstream" else 0,
                )
                calls += 1
                if err:
                    merged["truncated"] = True
                    continue
                for node in part.get("nodes") or []:
                    nodes.setdefault(node.get("id"), node)
                for key, value in edges.items():
                    for edge in part.get(key) or []:
                        value.setdefault((edge.get("fromEntity"), edge.get("toEntity")), edge)
        merged["nodes"] = {**nodes, merged["entity"].get("id"): merged["entity"]}
        merged.update({key: list(value.values()) for key, value in edges.items()})
        return merged, None

    async def get_openmetadata_lineage(
        table_fqn: str,
        upstream_depth: int = 3,
        downstream_depth: int = 2,
        include_columns: bool = False,
        include_sql: bool = False,
    ) -> str:
        """Where a table comes from and what uses it."""
        data, err = await _lineage(
            table_fqn,
            max(0, min(int(upstream_depth), _MAX_DEPTH)),
            max(0, min(int(downstream_depth), _MAX_DEPTH)),
        )
        if err:
            return err
        nodes = data["nodes"]

        def _label(node_id: Any) -> str:
            node = nodes.get(node_id) or {}
            return f"{node.get('fullyQualifiedName') or node_id} ({node.get('type') or 'table'})"

        root = data["entity"].get("fullyQualifiedName") or table_fqn
        lines = [f"Lineage of **{root}**"]
        columns: list[str] = []
        for title, key in (("Built from", "upstreamEdges"), ("Used by", "downstreamEdges")):
            edges = data[key]
            lines.append(f"\n{title} ({len(edges)} links):")
            for edge in edges:
                details = edge.get("lineageDetails") or {}
                pipeline = (details.get("pipeline") or {}).get("name")
                lines.append(
                    f"- {_label(edge.get('fromEntity'))} -> {_label(edge.get('toEntity'))}"
                    + (f" via {pipeline}" if pipeline else "")
                )
                # Only the column names: the edge also carries SQL, which is not copied.
                for link in details.get("columnsLineage") or []:
                    sources = ", ".join(map(str, link.get("fromColumns") or []))
                    columns.append(f"- {sources} -> {link.get('toColumn')}")
        if include_columns:
            lines.append("\nColumn links:\n" + ("\n".join(columns) or "none recorded"))
        if include_sql:
            chain = [root] + [
                str(nodes[n].get("fullyQualifiedName"))
                for n, _hops in _walk(data, "upstream")
                if (nodes.get(n) or {}).get("type") == "table"
            ]
            for name in chain[:_MAX_MODELS]:
                table, err = await _table(name, "dataModel")
                if err:
                    lines.append(f"\n{name}: its SQL could not be read.")
                    continue
                sql = _model_sql(table)
                if sql:
                    lines.append(f"\nSQL of {name}:\n```sql\n{sql[:_MAX_CHAIN_SQL]}\n```")
            if len(chain) > _MAX_MODELS:
                lines.append(f"\n{len(chain) - _MAX_MODELS} more tables upstream: read them one by one.")
        if data["truncated"]:
            lines.append("\nThe lineage is incomplete: read a table at the edge to go further.")
        return "\n".join(lines)

    async def _downstream(table_fqn: str, depth: int) -> tuple[dict | None, list[tuple[dict, int]], str | None]:
        data, err = await _lineage(table_fqn, 0, max(1, min(int(depth), _MAX_DEPTH)))
        if err:
            return None, [], err
        return data, [(data["nodes"].get(n) or {}, hops) for n, hops in _walk(data, "downstream")], None

    async def _described(nodes: list[tuple[dict, int]]) -> list[str]:
        """One line per downstream table, with its classification."""
        lines = []
        for node, hops in nodes[:_MAX_DETAILED]:
            name = str(node.get("fullyQualifiedName"))
            table, err = await _table(name, "tags,columns,owners")
            facts = "classification unreadable" if err else _classification(table)
            lines.append(f"- {name} (schema {_schema_of(name) or '?'}, {hops} steps) — {facts}")
        if len(nodes) > _MAX_DETAILED:
            lines.append(f"- … {len(nodes) - _MAX_DETAILED} more tables")
        return lines

    async def find_openmetadata_derived_tables(table_fqn: str, depth: int = 4) -> str:
        """Tables built from a table."""
        _data, downstream, err = await _downstream(table_fqn, depth)
        if err:
            return err
        tables = [(n, h) for n, h in downstream if n.get("type") == "table"]
        if not tables:
            return (
                f"The catalog records no table built from {table_fqn}. "
                "Either it is not transformed, or its lineage is not recorded."
            )
        return f"{len(tables)} tables are built from {table_fqn}:\n" + "\n".join(await _described(tables))

    async def get_openmetadata_impact(table_fqn: str, depth: int = 5) -> str:
        """Everything that depends on a table."""
        data, downstream, err = await _downstream(table_fqn, depth)
        if err:
            return err
        if not downstream:
            return f"The catalog records nothing downstream of {table_fqn}."
        groups: dict[str, list[tuple[dict, int]]] = {}
        for node, hops in downstream:
            groups.setdefault(str(node.get("type") or "table"), []).append((node, hops))
        lines = [
            f"Downstream of **{table_fqn}**: " + ", ".join(f"{len(v)} {kind}" for kind, v in sorted(groups.items()))
        ]
        for kind, members in sorted(groups.items()):
            lines.append(f"\n{kind}:")
            if kind == "table":
                lines.extend(await _described(members))
                continue
            for node, _hops in members:
                lines.append(f"- {node.get('displayName') or node.get('name')} — {node.get('fullyQualifiedName')}")
        if data["truncated"]:
            lines.append("\nThe lineage is incomplete: more may depend on this table.")
        return "\n".join(lines)

    async def get_openmetadata_data_quality(table_fqn: str, limit: int = 100) -> str:
        """Quality checks of a table and their latest status."""
        data, err = await _get(
            "dataQuality/testCases",
            "read data quality",
            {
                "entityLink": f"<#E::table::{table_fqn}>",
                "fields": "testCaseResult,testDefinition",
                "limit": max(1, min(int(limit), _MAX_LISTED)),
                "includeAllTests": "true",
            },
        )
        if err:
            return err
        cases = data.get("data") or []
        if not cases:
            return f"No quality check is defined on {table_fqn}: its quality is unknown, not good."
        # Names and statuses only: parameters and result messages can quote data values.
        statuses = [str((c.get("testCaseResult") or {}).get("testCaseStatus") or "never run") for c in cases]
        summary = ", ".join(f"{statuses.count(s)} {s}" for s in sorted(set(statuses)))
        lines = [f"{len(cases)} checks on {table_fqn}: {summary}"]
        for case, status in zip(cases, statuses, strict=True):
            kind = (case.get("testDefinition") or {}).get("name")
            lines.append(f"- {status}: {case.get('name')}" + (f" ({kind})" if kind else ""))
        return "\n".join(lines)

    text = {"type": "string"}
    fqn = {"type": "string", "description": "Fully qualified table name, as search returns it"}
    flag = {"type": "boolean", "default": False}

    def _number(default: int, maximum: int) -> dict:
        return {"type": "integer", "default": default, "description": f"At most {maximum}"}

    def _tool(handler: Any, description: str, properties: dict, required: list[str], priority: int) -> ToolDefinition:
        executor.register(handler.__name__, handler)
        return ToolDefinition(
            name=handler.__name__,
            effects=Effects.READ,
            description=f"{description} Metadata only, never data values.",
            priority=priority,
            input_schema={"type": "object", "properties": properties, "required": required},
            source="integration:openmetadata",
        )

    words = {"type": "string", "description": "One or two words naming the data, such as 'sales'"}
    return [
        _tool(
            search_openmetadata_tables,
            "Search the data catalog for tables: description, tier (criticality), sensitivity, owners.",
            {"query": words, "limit": _number(10, _MAX_RESULTS)},
            ["query"],
            0,
        ),
        _tool(
            get_openmetadata_table,
            "Describe one table: columns with their sensitivity, tier, owners, and on request the SQL that builds it.",
            {"table_fqn": fqn, "include_sql": flag},
            ["table_fqn"],
            0,
        ),
        _tool(
            get_openmetadata_lineage,
            "Where a table comes from and what uses it, on request with column links and the SQL of the chain.",
            {
                "table_fqn": fqn,
                "upstream_depth": _number(3, _MAX_DEPTH),
                "downstream_depth": _number(2, _MAX_DEPTH),
                "include_columns": flag,
                "include_sql": flag,
            },
            ["table_fqn"],
            1,
        ),
        _tool(
            find_openmetadata_derived_tables,
            "List the tables built from a table, to tell whether ingested data has been transformed.",
            {"table_fqn": fqn, "depth": _number(4, _MAX_DEPTH)},
            ["table_fqn"],
            1,
        ),
        _tool(
            list_openmetadata_sensitive_tables,
            "List the tables tagged as holding sensitive or personal data, with the tagged columns.",
            {"tag": {**text, "default": _SENSITIVE_TAG}, "limit": _number(100, _MAX_LISTED)},
            [],
            1,
        ),
        _tool(list_openmetadata_schemas, "List every database schema.", {}, [], 2),
        _tool(
            list_openmetadata_tables,
            "List the tables of one schema with their tier and sensitivity.",
            {"schema_fqn": text, "limit": _number(100, _MAX_LISTED)},
            ["schema_fqn"],
            2,
        ),
        _tool(
            search_openmetadata_assets,
            "Search every kind of asset: dashboards, charts, pipelines, tables.",
            {"query": words, "limit": _number(10, _MAX_RESULTS)},
            ["query"],
            2,
        ),
        _tool(
            get_openmetadata_impact,
            "Everything that depends on a table: tables, dashboards, charts and pipelines.",
            {"table_fqn": fqn, "depth": _number(5, _MAX_DEPTH)},
            ["table_fqn"],
            2,
        ),
        _tool(
            get_openmetadata_data_quality,
            "The quality checks of a table and their latest status.",
            {"table_fqn": fqn, "limit": _number(100, _MAX_LISTED)},
            ["table_fqn"],
            2,
        ),
    ]
