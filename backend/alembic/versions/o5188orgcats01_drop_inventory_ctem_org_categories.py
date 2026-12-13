"""split the inventory writes into their own group, drop the inventory and CTEM organization categories

#5188: the inventory and CTEM categories (``DOMAIN_CATEGORIES`` in
``app.services.organization_context_categories``) are read with their domain
tools now (``get_inventory_summary``, ``search_assets``, ``search_software``,
``get_ctem_signals_settings``, ``get_ctem_cases_settings``); a selection can no
longer name them. This migration rewrites the stored selections into that form:

- ``agents.organization_context_categories`` and
  ``assignments.organization_context_categories``: the moved names are dropped,
  the order of the others kept; ``NULL`` (inherit) stays ``NULL``. A list left
  empty by the drop stays an explicit empty list: the agent preloaded nothing
  else, so its prompt is unchanged apart from the moved categories.
- ``platform_settings.organization_context_categories``: the same drop.

The readers already drop the moved names (``normalize_categories``), so the
rewrite only makes the stored rows match what is read.

The inventory writes (rows, imports, syncs) leave the ``organization_context``
built-in group for their own ``inventory`` group, bound by the same
administrator rule. So no agent loses a tool it holds today:

- ``agents.builtin_tool_ids`` / ``assignments.builtin_tool_ids`` (when the
  column exists): a row carrying ``organization_context`` gains ``inventory``
  right after it, unless already there.
- ``builtin_allowed_tools``: the inventory functions an
  ``organization_context`` list names (current or former names) move to an
  ``inventory`` list; a row whose ``organization_context`` list named none of
  them gets an empty ``inventory`` list, so the split never widens a scope.

Idempotent. Downgrade is a no-op: the dropped names are not restored (they are
no longer selectable) and an ``inventory`` binding is kept (its functions were
the profile group's).

Revision ID: o5188orgcats01
Revises: o5150assetown01
Create Date: 2026-12-12 14:10:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "o5188orgcats01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "o5150assetown01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES: tuple[str, ...] = ("agents", "assignments", "platform_settings")
_COLUMN = "organization_context_categories"
#: The names dropped, written out: a migration never imports a list that later releases may change.
_MOVED: frozenset[str] = frozenset(
    {
        "assets_exposure",
        "asset_groups",
        "software",
        "attack_surface",
        "owned_domains",
        "address_ranges",
        "prioritization_policy",
        "validation_sample_groups",
        "validation_reachability_controls",
    }
)


_PROFILE_GROUP = "organization_context"
_INVENTORY_GROUP = "inventory"
#: The inventory functions, current and former names, written out as above.
_INVENTORY_FUNCTIONS: frozenset[str] = frozenset(
    {
        "upsert_inventory_rows",
        "remove_inventory_rows",
        "run_inventory_import",
        "list_inventory_syncs",
        "create_inventory_sync",
        "update_inventory_sync",
        "run_inventory_sync",
        "upsert_organization_rows",
        "remove_organization_rows",
        "run_organization_import",
        "list_organization_syncs",
        "create_organization_sync",
        "update_organization_sync",
        "run_organization_sync",
    }
)


def _columns(conn, table: str) -> set[str]:
    rows = conn.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table"
        ),
        {"table": table},
    )
    return {row[0] for row in rows}


def _load(value):
    if value is None or isinstance(value, list):
        return value
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError):
        return None
    return loaded if isinstance(loaded, list) else None


def _load_map(value):
    if value is None or isinstance(value, dict):
        return value
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def split_selection(ids, allowed) -> tuple[list | None, dict | None]:
    """*ids* and *allowed* with the inventory group split out of the profile group (pure)."""
    new_ids = ids
    if isinstance(ids, list) and _PROFILE_GROUP in ids and _INVENTORY_GROUP not in ids:
        at = ids.index(_PROFILE_GROUP) + 1
        new_ids = [*ids[:at], _INVENTORY_GROUP, *ids[at:]]
    new_allowed = allowed
    if isinstance(allowed, dict) and isinstance(allowed.get(_PROFILE_GROUP), list):
        profile = allowed[_PROFILE_GROUP]
        moved = [fn for fn in profile if fn in _INVENTORY_FUNCTIONS]
        existing = allowed.get(_INVENTORY_GROUP)
        target = list(dict.fromkeys([*(existing if isinstance(existing, list) else []), *moved]))
        candidate = dict(allowed)
        candidate[_PROFILE_GROUP] = [fn for fn in profile if fn not in _INVENTORY_FUNCTIONS]
        if _INVENTORY_GROUP not in allowed or isinstance(existing, list):
            candidate[_INVENTORY_GROUP] = target
        if candidate != allowed:
            new_allowed = candidate
    return new_ids, new_allowed


def kept(value) -> list | None:
    """*value* without the moved names, ``None`` when it is not a stored list."""
    names = _load(value)
    if names is None:
        return None
    return [name for name in names if str(name or "").strip().lower() not in _MOVED]


def _split_groups(conn) -> None:
    for table in ("agents", "assignments"):
        cols = _columns(conn, table)
        if "builtin_allowed_tools" not in cols:
            continue
        has_ids = "builtin_tool_ids" in cols
        select_ids = "builtin_tool_ids" if has_ids else "NULL"
        rows = conn.execute(
            sa.text(
                f"SELECT id, {select_ids} AS ids, builtin_allowed_tools AS allowed FROM {table} "  # noqa: S608 - table fixed
                f"WHERE CAST({select_ids} AS TEXT) LIKE CAST(:marker AS text) OR CAST(builtin_allowed_tools AS TEXT) LIKE CAST(:marker AS text)"
            ),
            {"marker": f"%{_PROFILE_GROUP}%"},
        ).fetchall()
        for row in rows:
            ids, allowed = _load(row.ids), _load_map(row.allowed)
            new_ids, new_allowed = split_selection(ids, allowed)
            if (not has_ids or new_ids == ids) and new_allowed == allowed:
                continue
            sets = ["builtin_allowed_tools = CAST(:allowed AS JSON)"]
            params = {"id": row.id, "allowed": json.dumps(new_allowed) if new_allowed else None}
            if has_ids:
                sets.append("builtin_tool_ids = CAST(:ids AS JSON)")
                params["ids"] = json.dumps(new_ids)
            conn.execute(sa.text(f"UPDATE {table} SET {', '.join(sets)} WHERE id = :id"), params)  # noqa: S608


def upgrade() -> None:
    conn = op.get_bind()
    _split_groups(conn)
    for table in _TABLES:
        if _COLUMN not in _columns(conn, table):
            continue
        rows = conn.execute(
            sa.text(
                f"SELECT id, {_COLUMN} AS cats FROM {table} WHERE {_COLUMN} IS NOT NULL"  # noqa: S608 - table from _TABLES
            )
        ).fetchall()
        for row in rows:
            before = _load(row.cats)
            after = kept(row.cats)
            if before is None or after == before:
                continue
            conn.execute(
                sa.text(f"UPDATE {table} SET {_COLUMN} = CAST(:cats AS JSON) WHERE id = :id"),  # noqa: S608
                {"id": row.id, "cats": json.dumps(after)},
            )


def downgrade() -> None:
    """No-op: the moved categories are no longer selectable, so they are not restored."""
