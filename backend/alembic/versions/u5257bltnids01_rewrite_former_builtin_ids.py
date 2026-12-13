"""rewrite every stored former built-in tool id and function name to its current one

#5257: the release carries no former built-in id and no former function name.
The runtime no longer folds them (``app.services.builtin_tool_aliases`` is gone
but for the organization context block #5253 removes) and every write path
refuses them, so the stored selections are rewritten here, once:

- ``agents``: ``builtin_tool_ids`` and ``builtin_allowed_tools`` folded into
  the current groups (a former id becomes its group, scoped to the functions it
  granted; a list keyed by a former id moves under its group); the function
  names of every allow list and of ``tool_deny_list`` renamed
  (``read_file`` -> ``runner_read_file``, ``*_concierge_*`` -> ``*_health_*``);
  a group the fold scoped while no list of the row named it is marked
  platform-written in ``config.builtin_scope_implicit`` (#39), so the functions
  later releases add to it still reach the agent.
- ``assignments``: ``builtin_allowed_tools`` the same way (``builtin_tool_ids``
  too when the column exists).
- ``general_assistant_config.builtin_tool_ids`` and ``users.ga_builtin_tool_ids``:
  a former id becomes its group (the General Assistant has no allow list).
- ``conversations.tool_overrides_json``: the ``builtin_tool_ids`` and
  ``default_tool_ids`` of a saved chat tool selection.
- ``flows.graph`` / ``flow_versions.graph``: a Tool node value
  ``builtin:<former id>`` becomes ``builtin:<group>``.

The fold is the frozen ``app.core.migration_builtin_fold`` (the maps as they
were when the runtime dropped them; never edited). Row by row in Python on the
rows a text filter selects, updates sent 5000 at a time. Idempotent: a current
row is left unchanged, so a second run writes nothing. Each table or column
absent on this database is skipped (read from information_schema).

Downgrade is a documented no-op, as ``s2443ctemgrp01``: a group grants a
superset of each former id it took, and nothing tells which former id a row
held, so nothing can be split back.

Revision ID: u5257bltnids01
Revises: u5257dashviews01
Create Date: 2026-12-13 11:00:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from types import ModuleType
from typing import Any

import sqlalchemy as sa

from alembic import op

revision: str = "u5257bltnids01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "u5257dashviews01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BATCH = 5000
IMPLICIT_SCOPE_CONFIG_KEY = "builtin_scope_implicit"


def _fold() -> ModuleType:
    from app.core import migration_builtin_fold

    return migration_builtin_fold


def former_ids() -> tuple[str, ...]:
    """Every former group id the fold knows, merged or renamed."""
    fold = _fold()
    return (*fold.BUILTIN_GROUP_ALIASES, *fold.RENAMED_BUILTIN_GROUPS)


def former_function_names() -> tuple[str, ...]:
    return tuple(_fold().RENAMED_BUILTIN_FUNCTIONS)


def _load(value: Any) -> Any:
    if value is None or isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _renamed_functions(allowed: dict[str, Any] | None) -> dict[str, Any] | None:
    if not allowed:
        return allowed or None
    fold = _fold()
    return {
        str(group): (
            None if names is None else list(dict.fromkeys(fold.current_function_name(str(name)) for name in names))
        )
        for group, names in allowed.items()
    }


def _current_ids(ids: list[Any] | None) -> list[str]:
    """Group ids only: each former id becomes its group, once, in order."""
    fold = _fold()
    current: list[str] = fold.canonical_builtin_selection([str(i) for i in ids or []], None)[0]
    return current


def agent_selection(
    ids: list[Any] | None, allowed: dict[str, Any] | None, deny: list[Any] | None, config: dict[str, Any] | None
) -> tuple[list[str], dict[str, Any] | None, list[str] | None, dict[str, Any] | None]:
    """One agent row rewritten to current ids and names. Pure, idempotent."""
    fold = _fold()
    new_ids, new_allowed = fold.canonical_builtin_selection([str(i) for i in ids or []], allowed)
    new_allowed = _renamed_functions(new_allowed)
    new_deny = list(dict.fromkeys(fold.current_function_name(str(name)) for name in deny)) if deny else deny or None
    implicit = fold.platform_scoped_groups(allowed, new_allowed)
    new_config = config
    if implicit:
        new_config = dict(config or {})
        marked = [g for g in new_config.get(IMPLICIT_SCOPE_CONFIG_KEY) or [] if isinstance(g, str)]
        new_config[IMPLICIT_SCOPE_CONFIG_KEY] = list(dict.fromkeys([*marked, *implicit]))
    return new_ids, new_allowed, new_deny, new_config


def assignment_allowed(allowed: dict[str, Any] | None) -> dict[str, Any] | None:
    """One assignment allow list rewritten (no id list: keys fold into groups). Pure."""
    return _renamed_functions(_fold().canonical_builtin_selection((), allowed)[1])


def saved_tool_selection(payload: dict[str, Any]) -> dict[str, Any]:
    """A saved chat tool selection with its built-in ids current. Pure."""
    out = dict(payload)
    formers = set(former_ids())
    for key in ("builtin_tool_ids", "default_tool_ids"):
        values = out.get(key)
        if isinstance(values, list) and any(str(v) in formers for v in values):
            rewritten: list[str] = []
            for value in values:
                text = str(value)
                if text in formers:
                    text = _current_ids([text])[0]
                if text not in rewritten:
                    rewritten.append(text)
            out[key] = rewritten
    return out


def flow_graph(graph: Any) -> Any:
    """A flow graph with every ``builtin:<former id>`` value current. Pure."""
    formers = set(former_ids())

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            out: list[Any] = []
            for item in node:
                new = walk(item)
                if new not in out or not isinstance(new, str):
                    out.append(new)
            return out
        if isinstance(node, str) and node.startswith("builtin:") and node[len("builtin:") :] in formers:
            return "builtin:" + _current_ids([node[len("builtin:") :]])[0]
        return node

    return walk(graph)


def _columns(conn: sa.engine.Connection, table: str) -> set[str]:
    rows = conn.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table"
        ),
        {"table": table},
    )
    return {row[0] for row in rows}


def _like_any(columns: Sequence[str], needles: Sequence[str]) -> tuple[str, dict[str, str]]:
    params = {f"n{i}": f'%"{needle}"%' for i, needle in enumerate(needles)}
    clause = " OR ".join(f"CAST({column} AS TEXT) LIKE :{name}" for column in columns for name in params)
    return clause, params


def _flush(conn: sa.engine.Connection, sql: str, pending: list[dict[str, Any]]) -> None:
    if pending:
        conn.execute(sa.text(sql), pending)
        pending.clear()


def _dump(value: Any) -> str | None:
    return None if value is None else json.dumps(value)


def _rewrite_agents(conn: sa.engine.Connection) -> None:
    cols = _columns(conn, "agents")
    if not {"builtin_tool_ids", "builtin_allowed_tools"} <= cols:
        return
    has_deny, has_config = "tool_deny_list" in cols, "config" in cols
    read = ["builtin_tool_ids", "builtin_allowed_tools"] + (["tool_deny_list"] if has_deny else [])
    clause, params = _like_any(read, (*former_ids(), *former_function_names()))
    select_cols = ", ".join(["id", *read, *(["config"] if has_config else [])])
    rows = conn.execute(sa.text(f"SELECT {select_cols} FROM agents WHERE {clause}"), params).mappings()  # noqa: S608 - literals only
    sets = ["builtin_tool_ids = CAST(:ids AS JSON)", "builtin_allowed_tools = CAST(:allowed AS JSON)"]
    if has_deny:
        sets.append("tool_deny_list = CAST(:deny AS JSON)")
    if has_config:
        sets.append("config = CAST(:config AS JSON)")
    sql = f"UPDATE agents SET {', '.join(sets)} WHERE id = :id"  # noqa: S608 - literals only
    pending: list[dict[str, Any]] = []
    for row in rows:
        ids, allowed = _load(row["builtin_tool_ids"]) or [], _load(row["builtin_allowed_tools"])
        deny = _load(row["tool_deny_list"]) if has_deny else None
        config = _load(row["config"]) if has_config else None
        new = agent_selection(ids, allowed, deny, config)
        if new == (ids, allowed or None, deny or None, config):
            continue
        pending.append(
            {
                "id": row["id"],
                "ids": _dump(new[0]),
                "allowed": _dump(new[1]),
                "deny": _dump(new[2]),
                "config": _dump(new[3]),
            }
        )
        if len(pending) >= BATCH:
            _flush(conn, sql, pending)
    _flush(conn, sql, pending)


def _rewrite_assignments(conn: sa.engine.Connection) -> None:
    cols = _columns(conn, "assignments")
    if "builtin_allowed_tools" not in cols:
        return
    has_ids = "builtin_tool_ids" in cols
    read = ["builtin_allowed_tools"] + (["builtin_tool_ids"] if has_ids else [])
    clause, params = _like_any(read, (*former_ids(), *former_function_names()))
    rows = conn.execute(sa.text(f"SELECT id, {', '.join(read)} FROM assignments WHERE {clause}"), params).mappings()  # noqa: S608
    sets = ["builtin_allowed_tools = CAST(:allowed AS JSON)"] + (
        ["builtin_tool_ids = CAST(:ids AS JSON)"] if has_ids else []
    )
    sql = f"UPDATE assignments SET {', '.join(sets)} WHERE id = :id"  # noqa: S608 - literals only
    pending: list[dict[str, Any]] = []
    for row in rows:
        allowed = _load(row["builtin_allowed_tools"])
        if has_ids:
            ids = _load(row["builtin_tool_ids"]) or []
            new_ids, new_allowed, _deny, _config = agent_selection(ids, allowed, None, None)
        else:
            ids, new_ids, new_allowed = [], [], assignment_allowed(allowed)
        if new_ids == ids and new_allowed == (allowed or None):
            continue
        pending.append({"id": row["id"], "allowed": _dump(new_allowed), "ids": _dump(new_ids)})
        if len(pending) >= BATCH:
            _flush(conn, sql, pending)
    _flush(conn, sql, pending)


def _rewrite_id_list(conn: sa.engine.Connection, table: str, column: str) -> None:
    if column not in _columns(conn, table):
        return
    clause, params = _like_any([column], former_ids())
    rows = conn.execute(sa.text(f"SELECT id, {column} AS ids FROM {table} WHERE {clause}"), params).mappings()  # noqa: S608
    sql = f"UPDATE {table} SET {column} = CAST(:ids AS JSON) WHERE id = :id"  # noqa: S608 - literals only
    pending: list[dict[str, Any]] = []
    for row in rows:
        ids = _load(row["ids"])
        if not isinstance(ids, list):
            continue
        new_ids = _current_ids(ids)
        if new_ids == ids:
            continue
        pending.append({"id": row["id"], "ids": json.dumps(new_ids)})
        if len(pending) >= BATCH:
            _flush(conn, sql, pending)
    _flush(conn, sql, pending)


def _rewrite_saved_selections(conn: sa.engine.Connection) -> None:
    if "tool_overrides_json" not in _columns(conn, "conversations"):
        return
    clause, params = _like_any(["tool_overrides_json"], former_ids())
    select = f"SELECT id, tool_overrides_json AS payload FROM conversations WHERE {clause}"  # noqa: S608
    rows = conn.execute(sa.text(select), params).mappings()
    sql = "UPDATE conversations SET tool_overrides_json = :payload WHERE id = :id"
    pending: list[dict[str, Any]] = []
    for row in rows:
        payload = _load(row["payload"])
        if not isinstance(payload, dict):
            continue
        new = saved_tool_selection(payload)
        if new == payload:
            continue
        pending.append({"id": row["id"], "payload": json.dumps(new)})
        if len(pending) >= BATCH:
            _flush(conn, sql, pending)
    _flush(conn, sql, pending)


def _rewrite_flow_graphs(conn: sa.engine.Connection, table: str) -> None:
    if "graph" not in _columns(conn, table):
        return
    params = {f"n{i}": f'%"builtin:{tool_id}"%' for i, tool_id in enumerate(former_ids())}
    clause = " OR ".join(f"CAST(graph AS TEXT) LIKE :{name}" for name in params)
    rows = conn.execute(sa.text(f"SELECT id, graph FROM {table} WHERE {clause}"), params).mappings()  # noqa: S608
    sql = f"UPDATE {table} SET graph = CAST(:graph AS JSON) WHERE id = :id"  # noqa: S608 - literals only
    pending: list[dict[str, Any]] = []
    for row in rows:
        graph = _load(row["graph"])
        new = flow_graph(graph)
        if new == graph:
            continue
        pending.append({"id": row["id"], "graph": json.dumps(new)})
        if len(pending) >= BATCH:
            _flush(conn, sql, pending)
    _flush(conn, sql, pending)


def upgrade() -> None:
    conn = op.get_bind()
    _rewrite_agents(conn)
    _rewrite_assignments(conn)
    _rewrite_id_list(conn, "general_assistant_config", "builtin_tool_ids")
    _rewrite_id_list(conn, "users", "ga_builtin_tool_ids")
    _rewrite_saved_selections(conn)
    _rewrite_flow_graphs(conn, "flows")
    _rewrite_flow_graphs(conn, "flow_versions")


def downgrade() -> None:
    """No-op: a group grants a superset of each former id it took (see the module docstring)."""
