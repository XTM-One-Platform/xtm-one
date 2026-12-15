"""one company-managed shared-state row per owner agent and key (#2938)

An unfiled company-managed row belongs to its fleet whoever created it, yet
the only unique index on unfiled rows is ``(user_id, key)``: two runs acting
for different people (or for none, NULLs being distinct) could each create
the fleet's entry under one key, and a key lookup (``LIMIT 1``) reaches one
of them only. This revision adds ``uq_shared_states_managed_owner_key``
``(owner_agent_id, key) WHERE workspace_id IS NULL AND is_company_managed``.

The rows that already break it are settled first, without losing data: per
group, the most recently updated row (an active one before a resolved one)
stays under the key and takes every top-level value key it lacks from the
others, and their notes; each other row is kept, resolved, under
``<key>#dup-<id8>`` with a note naming the row it was merged into, so its
whole value stays readable until the retention sweep purges it.

The index is built in place inside an autocommit block (``required=True``:
a failure is raised and the startup runner retries it). Downgrade drops the
index; the merged rows are not split again.

Revision ID: s2938ssmanaged1
Revises: e2508bare01
Create Date: 2026-11-29 06:00:00.000000
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (create_index_in_place, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "s2938ssmanaged1"
down_revision: str | Sequence[str] | None = "e2508bare01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "uq_shared_states_managed_owner_key"
_SCOPE = "workspace_id IS NULL AND is_company_managed IS TRUE"
_KEY_MAX = 200
_MAX_NOTES = 200

_TABLE = sa.table(
    "shared_states",
    sa.column("id"),
    sa.column("key", sa.String()),
    sa.column("value", sa.JSON()),
    sa.column("notes", sa.JSON()),
    sa.column("status", sa.String()),
    sa.column("resolved_at", sa.DateTime(timezone=True)),
    sa.column("updated_at", sa.DateTime(timezone=True)),
)


def archived_key(key: str, row_id: str) -> str:
    """The key a merged duplicate is kept under, within the key length."""
    suffix = f"#dup-{str(row_id)[:8]}"
    return key[: _KEY_MAX - len(suffix)] + suffix


def merge_values(keeper: object, others: Sequence[object]) -> dict[str, Any]:
    """The keeper's value with each top-level key it lacks taken from *others*, in order."""
    merged = dict(keeper) if isinstance(keeper, dict) else {}
    for value in others:
        if isinstance(value, dict):
            for name, item in value.items():
                merged.setdefault(name, item)
    return merged


def merge_notes(keeper: object, others: Sequence[object], note: dict[str, Any]) -> list[dict[str, Any]]:
    """Every note of the group in time order, *note* last, capped as the service caps them."""
    notes: list[dict[str, Any]] = [n for n in (keeper if isinstance(keeper, list) else []) if isinstance(n, dict)]
    for log in others:
        notes.extend(n for n in (log if isinstance(log, list) else []) if isinstance(n, dict))
    notes.sort(key=lambda n: str(n.get("at") or ""))
    notes.append(note)
    return notes[-_MAX_NOTES:]


def _rank(row: Any) -> tuple[bool, datetime]:
    """Keeper first: an active row, then the most recently updated."""
    updated = row.updated_at or datetime.min.replace(tzinfo=UTC)
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    return (row.status == "active", updated)


def merge_duplicates(conn: sa.Connection) -> int:
    """Settle every group breaking the index; the number of rows moved off their key."""
    groups = conn.execute(
        sa.text(
            "SELECT owner_agent_id, key FROM shared_states "  # noqa: S608 - constant scope
            f"WHERE {_SCOPE} AND owner_agent_id IS NOT NULL "
            "GROUP BY owner_agent_id, key HAVING count(*) > 1"
        )
    ).fetchall()
    moved = 0
    now = datetime.now(UTC)
    for owner, key in groups:
        rows = list(
            conn.execute(
                sa.text(
                    "SELECT id, key, value, notes, status, updated_at FROM shared_states "  # noqa: S608
                    f"WHERE {_SCOPE} AND owner_agent_id = :owner AND key = :key FOR UPDATE"
                ),
                {"owner": owner, "key": key},
            ).fetchall()
        )
        if len(rows) < 2:
            continue
        rows.sort(key=_rank, reverse=True)
        keeper, others = rows[0], rows[1:]
        other_ids = [str(r.id) for r in others]
        note = {
            "at": now.isoformat(),
            "agent_id": None,
            "note": (
                f"migration {revision}: merged {len(others)} duplicate row(s) of this key "
                f"({', '.join(other_ids)}); their value keys this row lacked were copied, "
                "each is kept resolved under <key>#dup-<id8>."
            ),
        }
        conn.execute(
            sa.update(_TABLE)
            .where(_TABLE.c.id == keeper.id)
            .values(
                value=merge_values(keeper.value, [r.value for r in others]),
                notes=merge_notes(keeper.notes, [r.notes for r in others], note),
            )
        )
        for row in others:
            log = [n for n in (row.notes if isinstance(row.notes, list) else []) if isinstance(n, dict)]
            log.append(
                {
                    "at": now.isoformat(),
                    "agent_id": None,
                    "note": f"migration {revision}: duplicate of {key!r}, merged into {keeper.id}.",
                }
            )
            conn.execute(
                sa.update(_TABLE)
                .where(_TABLE.c.id == row.id)
                .values(
                    key=archived_key(key, str(row.id)),
                    status="resolved",
                    resolved_at=now,
                    notes=log[-_MAX_NOTES:],
                )
            )
            moved += 1
    return moved


def _has_index(conn: sa.Connection) -> bool:
    return bool(conn.execute(sa.text("SELECT 1 FROM pg_indexes WHERE indexname = :n"), {"n": INDEX}).scalar())


def upgrade() -> None:
    conn = op.get_bind()
    if _has_index(conn):
        return
    merge_duplicates(conn)
    with op.get_context().autocommit_block():
        create_index_in_place(
            conn,
            INDEX,
            "shared_states",
            f"(owner_agent_id, key) WHERE {_SCOPE}",
            unique=True,
            required=True,
        )


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_index(conn):
        return
    terminate_lock_holders(conn, "shared_states")
    set_lock_timeout(conn)
    op.execute(f"DROP INDEX IF EXISTS {INDEX}")
