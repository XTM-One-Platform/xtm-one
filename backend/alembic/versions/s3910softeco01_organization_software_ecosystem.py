"""organization_software keyed by vendor, product and language ecosystem

A language package that shares its name with one of another ecosystem (``tar``
of npm and ``tar`` of cargo) was folded into one software record, its versions
mixed and its purl the first one read. ``organization_software`` gains
``ecosystem`` (the purl type of a language package, empty for any other
software) and its unique key ``uq_organization_software_key`` moves from
``(organization_id, vendor_key, product_key)`` to the same plus ``ecosystem``.

The column is ``NOT NULL DEFAULT ''``: a constant default, so the ``ADD COLUMN``
is metadata-only and every existing record keeps an empty ecosystem, unique as
before. The new unique index is built in place first, then the constraint is
moved onto it under the canonical recipe (terminate_lock_holders ->
set_lock_timeout -> guarded DDL), keeping its name.

No data is rewritten here. A synced record that mixes ecosystems is split by the
next rebuild of its organization's asset store (``organization_asset_store.
ensure_built`` probes for one and rebuilds once): the record keeps its id for
the ecosystem of its own purl, the other ecosystems get records of their own,
and every installation is relinked to the version of its purl.

The downgrade moves the constraint back once no vendor and product has two
records; with split records left it refuses, naming the count, rather than
merging them.

Revision ID: s3910softeco01
Revises: z3906trplan01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (column_exists, create_index_in_place,
                                    set_lock_timeout, terminate_lock_holders)

revision: str = "s3910softeco01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "z3906trplan01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "organization_software"
_COLUMN = "ecosystem"
_CONSTRAINT = "uq_organization_software_key"
_OLD_KEY = ("organization_id", "vendor_key", "product_key")
_NEW_KEY = (*_OLD_KEY, _COLUMN)
_NEW_INDEX = "uq_organization_software_key_3910"
_OLD_INDEX = "uq_organization_software_key_old"


def _key(conn: sa.engine.Connection) -> tuple[str, ...] | None:
    """The columns of the unique constraint, in order; None without one."""
    row = conn.execute(
        sa.text(
            """
            SELECT array_agg(a.attname ORDER BY k.ordinality)
            FROM pg_constraint c
            JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ordinality) ON true
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
            WHERE c.conname = :name AND c.conrelid = to_regclass(:table)
            """
        ),
        {"name": _CONSTRAINT, "table": _TABLE},
    ).scalar()
    return tuple(row) if row else None


def _move_key(conn: sa.engine.Connection, columns: tuple[str, ...], index: str) -> None:
    """Put the unique constraint on *columns*: build *index* in place, then move the constraint onto it."""
    if _key(conn) == columns:
        return
    with op.get_context().autocommit_block():
        create_index_in_place(conn, index, _TABLE, f"({', '.join(columns)})", unique=True, required=True)
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(
        f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_CONSTRAINT}, "
        f"ADD CONSTRAINT {_CONSTRAINT} UNIQUE USING INDEX {index}"
    )


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    if not column_exists(conn, _TABLE, _COLUMN):
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} VARCHAR(20) NOT NULL DEFAULT ''")
    _move_key(conn, _NEW_KEY, _NEW_INDEX)


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE) or not column_exists(conn, _TABLE, _COLUMN):
        return
    split = conn.execute(
        sa.text(
            f"SELECT count(*) FROM (SELECT 1 FROM {_TABLE} "  # noqa: S608 - constant identifiers
            "GROUP BY organization_id, vendor_key, product_key HAVING count(*) > 1) s"
        )
    ).scalar()
    if split:
        raise RuntimeError(
            f"{split} vendor and product key(s) of {_TABLE} hold records of several ecosystems: "
            "delete the extra records before downgrading"
        )
    _move_key(conn, _OLD_KEY, _OLD_INDEX)
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
