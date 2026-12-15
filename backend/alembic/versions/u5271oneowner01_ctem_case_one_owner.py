"""CTEM cases: one owner, a team or a person, never both

#5271: a case routed to a team stored the team (``owner_group_id``) and a person
next to it (``owner_user_id``, the team's lead), so a team case showed two owners
and every team case named its lead. From this release a case is owned by a team
(``owner_group_id``, ``owner_user_id`` NULL) or by a person (``owner_user_id``,
``owner_group_id`` NULL), never both.

This migration, generic and for every case whatever its state:

1. replaces ``ck_ctem_cases_accepted_risk_complete`` so an accepted risk may be
   owned by a team (``owner_user_id`` or ``owner_group_id`` set);
2. clears ``owner_user_id`` on every case that has ``owner_group_id``, in batches;
3. adds ``ck_ctem_cases_one_owner`` (``owner_user_id IS NULL OR owner_group_id IS NULL``).

Lock profile (backend/AGENTS.md, rules 4 and 5): each constraint is added
``NOT VALID`` under ``terminate_lock_holders`` and ``set_lock_timeout`` (a
catalog change), then validated under ``SHARE UPDATE EXCLUSIVE``. The clearing
runs in an ``autocommit_block``: one ``UPDATE`` of at most ``BATCH`` rows per
commit, under the session ``lock_timeout``; an interrupted run resumes where it
stopped (a cleared row no longer matches).

Downgrade drops ``ck_ctem_cases_one_owner`` and puts the person-only accepted
risk constraint back ``NOT VALID`` (a team-owned accepted risk would fail its
validation); the cleared person is not restored: no lead is derived any more.

Revision ID: u5271oneowner01
Revises: s5257mutekind01
Create Date: 2026-12-13 10:20:00.000000
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (DEFAULT_LOCK_TIMEOUT, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "u5271oneowner01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s5257mutekind01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_TABLE = "ctem_cases"
_ONE_OWNER = "ck_ctem_cases_one_owner"
_ACCEPTED = "ck_ctem_cases_accepted_risk_complete"
#: Written out: a migration never imports a model's expression later releases may change.
_ACCEPTED_TEAM_OR_PERSON = (
    "state <> 'accepted_risk' OR ((owner_user_id IS NOT NULL OR owner_group_id IS NOT NULL)"
    " AND accepted_reason IS NOT NULL AND accepted_until IS NOT NULL)"
)
_ACCEPTED_PERSON = (
    "state <> 'accepted_risk' OR (owner_user_id IS NOT NULL"
    " AND accepted_reason IS NOT NULL AND accepted_until IS NOT NULL)"
)
_ONE_OWNER_CHECK = "owner_user_id IS NULL OR owner_group_id IS NULL"
#: Rows one batch clears, each batch committed on its own (rule 4).
BATCH = 5000

#: One batch: the team-owned cases that still name a person; a cleared row leaves the loop.
CLEAR = sa.text(
    """
    UPDATE ctem_cases SET owner_user_id = NULL
     WHERE id IN (
        SELECT id FROM ctem_cases
         WHERE owner_group_id IS NOT NULL AND owner_user_id IS NOT NULL
         LIMIT :batch
     )
    """
)


def _constraint_exists(conn: sa.engine.Connection, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
                "WHERE t.relname = :table AND c.conname = :name"
            ),
            {"table": _TABLE, "name": name},
        ).scalar()
    )


def _clear_in_batches(conn: sa.engine.Connection) -> int:
    """Run :data:`CLEAR` until it updates no row, under the session ``lock_timeout``; rows cleared."""
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    total = 0
    try:
        while True:
            updated = conn.execute(CLEAR, {"batch": BATCH}).rowcount
            if not updated:
                return total
            total += updated
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_ACCEPTED}"))
    op.execute(sa.text(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_ACCEPTED} CHECK ({_ACCEPTED_TEAM_OR_PERSON}) NOT VALID"))
    # Commits the catalog changes first: the batches never run under their lock.
    with op.get_context().autocommit_block():
        batch_conn = op.get_bind()
        cleared = _clear_in_batches(batch_conn)
        logger.info("#5271: the person owner cleared on %s team-owned CTEM case(s)", cleared)
    conn = op.get_bind()
    op.execute(sa.text(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_ACCEPTED}"))
    if not _constraint_exists(conn, _ONE_OWNER):
        terminate_lock_holders(conn, _TABLE)
        set_lock_timeout(conn)
        op.execute(sa.text(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_ONE_OWNER} CHECK ({_ONE_OWNER_CHECK}) NOT VALID"))
    op.execute(sa.text(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_ONE_OWNER}"))


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_ONE_OWNER}"))
    op.execute(sa.text(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_ACCEPTED}"))
    op.execute(sa.text(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_ACCEPTED} CHECK ({_ACCEPTED_PERSON}) NOT VALID"))
