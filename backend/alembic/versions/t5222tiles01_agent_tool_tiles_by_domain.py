"""agent tool tiles by domain: signals, inventory and findings, CTEM cases

#5222: the built-in groups follow the CTEM domains. Before this revision an
agent reached the inventory and CTEM functions through four sources:

- the ``ctem`` group: signals, triage, passes, signal administration, cases,
  stage assessment, ticket priorities, exposure findings, the CTEM settings
  reads and ``get_inventory_summary``;
- the ``organization_context`` group: ``update_organization`` (administrators);
- the ``inventory`` group (#5188): the inventory writes;
- the company context (``organization_context_mode`` not ``off``): ``get_organization``
  and the ten inventory reads (``search_assets`` ...).

After it, four homes: the ``signals`` tile, the ``inventory`` tile ("Inventory and
findings": reads, summary, findings, writes), the ``ctem`` tile (cases) and the
company context checkbox (``get_organization`` and ``update_organization`` only).
This migration rewrites the stored selections so no agent or assignment loses
a function it reaches today, and none gains one:

- ``builtin_tool_ids``: ``organization_context`` becomes ``inventory``; a row with
  ``ctem`` gains ``signals`` and ``inventory`` right after it; a row whose company
  context resolves on (``always``, or ``inherit`` without an ``off`` on the
  assignment) gains ``inventory``. Order kept, no id twice.
- ``builtin_allowed_tools``: a scoped ``ctem`` list keeps its case functions and
  hands its signal functions to ``signals`` and its findings and summary to
  ``inventory``; a scoped ``organization_context`` list hands its inventory
  functions to ``inventory`` (its profile functions ride with the checkbox). A
  tile gained only through the company context is scoped to the ten reads it
  offered, so a row never gains the writes or the findings it did not hold.

A ``NULL`` ``builtin_tool_ids`` (the default set) is left as is. Idempotent: a
second pass changes nothing (every gained id is already there). Downgrade is a
no-op: the former ids are read as their current ids (``RENAMED_BUILTIN_GROUPS``).

Revision ID: t5222tiles01
Revises: r5157ctemroles01
Create Date: 2026-12-12 18:50:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "t5222tiles01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r5157ctemroles01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROFILE = "organization_context"
_CTEM = "ctem"
_SIGNALS = "signals"
_INVENTORY = "inventory"

#: Written out: a migration never imports a list that later releases may change.
INVENTORY_READS: tuple[str, ...] = (
    "search_assets",
    "get_asset",
    "lookup_assets",
    "search_software",
    "get_software",
    "find_assets_running",
    "aggregate_inventory",
    "list_asset_groups",
    "list_primary_assets",
    "list_inventory_changes",
)
#: The functions of the ``ctem`` group that move to the ``signals`` tile.
SIGNAL_FUNCTIONS: frozenset[str] = frozenset(
    {
        "record_ctem_signal",
        "record_ctem_signals",
        "list_ctem_signals",
        "list_ctem_signal_sources",
        "triage_ctem_signals",
        "list_ctem_attack_surface_passes",
        "get_ctem_signal_purge",
        "purge_ctem_signals",
        "resume_ctem_signal_resync",
        "run_ctem_pass",
        "evaluate_ctem_signals",
        "count_ctem_signals",
        "get_ctem_pass_outcomes",
        "repair_ctem_signals",
        "get_ctem_signals_settings",
    }
)
#: The functions of the ``ctem`` group that move to the ``inventory`` tile.
CTEM_TO_INVENTORY: frozenset[str] = frozenset(
    {"list_exposure_findings", "get_exposure_finding", "get_inventory_summary"}
)
#: The inventory functions of the former profile group, current and former names.
PROFILE_TO_INVENTORY: frozenset[str] = frozenset(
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
#: [DEPRECATED] write names (#5188) under their current name.
FORMER_WRITE_NAMES: dict[str, str] = {
    "upsert_organization_rows": "upsert_inventory_rows",
    "remove_organization_rows": "remove_inventory_rows",
    "run_organization_import": "run_inventory_import",
    "list_organization_syncs": "list_inventory_syncs",
    "create_organization_sync": "create_inventory_sync",
    "update_organization_sync": "update_inventory_sync",
    "run_organization_sync": "run_inventory_sync",
}
#: Every function of the ``inventory`` tile, in the tile's order.
INVENTORY_TILE: tuple[str, ...] = (
    *INVENTORY_READS,
    "get_inventory_summary",
    "list_exposure_findings",
    "get_exposure_finding",
    "upsert_inventory_rows",
    "remove_inventory_rows",
    "run_inventory_import",
    "list_inventory_syncs",
    "create_inventory_sync",
    "update_inventory_sync",
    "run_inventory_sync",
)
_MODES = ("always", "off")


def context_on(assignment_mode: object = None, agent_mode: object = None) -> bool:
    """Whether the company context offered its tools: the most specific explicit mode wins, inherit is on."""
    for mode in (assignment_mode, agent_mode):
        value = str(mode or "").strip().lower()
        if value in _MODES:
            return value == "always"
    return True


def _add_after(ids: list, anchor: str | None, new: list[str]) -> list:
    out = list(ids)
    at = out.index(anchor) + 1 if anchor in out else len(out)
    for name in new:
        if name not in out:
            out.insert(at, name)
            at += 1
    return out


def needs_migration(ids, *, context: bool) -> bool:
    """Whether a stored selection is still in the former form (the idempotence guard).

    The former form is: the profile group bound, ``ctem`` bound without ``signals``, or
    the company context on without the ``inventory`` tile. A row already migrated holds
    none of them, so a second pass leaves it as it is.
    """
    if not isinstance(ids, list):
        return False
    held = set(ids)
    # #5188 bound ``inventory`` only next to the profile group, so a row holding
    # ``inventory`` without it is already in the tile form.
    return _PROFILE in held or (_CTEM in held and _SIGNALS not in held) or (context and _INVENTORY not in held)


def _grant(allowed, group: str) -> set[str] | None:
    """What *group* granted: ``None`` for every function (unscoped), else its list."""
    if not isinstance(allowed, dict) or not isinstance(allowed.get(group), list):
        return None
    return {str(fn) for fn in allowed[group]}


def _ordered(names: set[str], order: Sequence[str]) -> list[str]:
    return [*(fn for fn in order if fn in names), *sorted(names - set(order))]


def migrate_selection(ids, allowed, *, context: bool) -> tuple[list | None, dict | None]:
    """*ids* and *allowed* in the tile form (pure). Nothing gained, nothing lost.

    Each new tile is granted the union of what the former sources gave of its
    functions; a tile granted all of its functions is stored unscoped.
    """
    if not needs_migration(ids, context=context):
        return ids, allowed
    held = set(ids)
    split_ctem = _CTEM in held and _SIGNALS not in held
    out = list(dict.fromkeys(_INVENTORY if name == _PROFILE else name for name in ids))
    scopes: dict[str, set[str] | None] = {}

    inventory: set[str] = set()
    inventory_bound = False
    if context:
        inventory |= set(INVENTORY_READS)
        inventory_bound = True
    if split_ctem:
        ctem = _grant(allowed, _CTEM)
        scopes[_SIGNALS] = None if ctem is None else ctem & SIGNAL_FUNCTIONS
        scopes[_CTEM] = None if ctem is None else ctem - SIGNAL_FUNCTIONS - CTEM_TO_INVENTORY
        inventory |= CTEM_TO_INVENTORY if ctem is None else ctem & CTEM_TO_INVENTORY
        inventory_bound = True
        out = _add_after(out, _CTEM, [_SIGNALS, _INVENTORY])
    for source in (_PROFILE, _INVENTORY):
        if source in held:
            grant = _grant(allowed, source)
            writes = PROFILE_TO_INVENTORY if grant is None else grant & PROFILE_TO_INVENTORY
            inventory |= {FORMER_WRITE_NAMES.get(fn, fn) for fn in writes}
            inventory_bound = True
    if inventory_bound:
        scopes[_INVENTORY] = None if inventory >= set(INVENTORY_TILE) else inventory
        out = _add_after(out, None, [_INVENTORY])

    new_allowed = {k: v for k, v in allowed.items() if k != _PROFILE} if isinstance(allowed, dict) else {}
    for tile, scope in scopes.items():
        if scope is None:
            new_allowed.pop(tile, None)
        else:
            order = INVENTORY_TILE if tile == _INVENTORY else sorted(SIGNAL_FUNCTIONS) if tile == _SIGNALS else ()
            new_allowed[tile] = _ordered(scope, order)
    if not new_allowed and not isinstance(allowed, dict):
        return out, allowed
    return out, new_allowed or None


def _columns(conn, table: str) -> set[str]:
    rows = conn.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table"
        ),
        {"table": table},
    )
    return {row[0] for row in rows}


def _load(value, kind):
    if value is None or isinstance(value, kind):
        return value
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError):
        return None
    return loaded if isinstance(loaded, kind) else None


def _rewrite(conn, table: str, select_sql: str) -> None:
    for row in conn.execute(sa.text(select_sql)).fetchall():
        ids, allowed = _load(row.ids, list), _load(row.allowed, dict)
        new_ids, new_allowed = migrate_selection(
            ids, allowed, context=context_on(getattr(row, "a_mode", None), row.g_mode)
        )
        if new_ids == ids and new_allowed == allowed:
            continue
        conn.execute(
            sa.text(
                f"UPDATE {table} SET builtin_tool_ids = CAST(:ids AS JSON), "  # noqa: S608 - table fixed
                "builtin_allowed_tools = CAST(:allowed AS JSON) WHERE id = :id"
            ),
            {"id": row.id, "ids": json.dumps(new_ids), "allowed": json.dumps(new_allowed) if new_allowed else None},
        )


def upgrade() -> None:
    conn = op.get_bind()
    agent_cols = _columns(conn, "agents")
    needed = {"builtin_tool_ids", "builtin_allowed_tools", "organization_context_mode"}
    if needed <= agent_cols:
        _rewrite(
            conn,
            "agents",
            "SELECT id, builtin_tool_ids AS ids, builtin_allowed_tools AS allowed, "
            "organization_context_mode AS g_mode FROM agents WHERE builtin_tool_ids IS NOT NULL",
        )
    if needed <= _columns(conn, "assignments") and "organization_context_mode" in agent_cols:
        _rewrite(
            conn,
            "assignments",
            "SELECT w.id, w.builtin_tool_ids AS ids, w.builtin_allowed_tools AS allowed, "
            "w.organization_context_mode AS a_mode, a.organization_context_mode AS g_mode "
            "FROM assignments w JOIN agents a ON a.id = w.agent_id WHERE w.builtin_tool_ids IS NOT NULL",
        )


def downgrade() -> None:
    """No-op: the former ids are read as their current ids (``RENAMED_BUILTIN_GROUPS``)."""
