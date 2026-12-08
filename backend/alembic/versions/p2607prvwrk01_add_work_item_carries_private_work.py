"""add work_items.carries_private_work

``carries_private_work`` is set by the platform, never by an agent, when the
item is filed or updated from work that reads a person's private agent
memory (a conversation, a run or a flow run in a person's lane), and never
cleared: the inbox run, CI re-trigger and flow run the item starts then keep
a person's lane. A boolean with a constant default: ``ADD COLUMN`` is
metadata-only. No backfill: an item filed before the column still names
where it was filed (``conversation_id``, ``origin_run_id``,
``origin_flow_run_id``), which its reader falls back on
(``assignment_engine.work_item_carries_private_work``).

Revision ID: p2607prvwrk01
Revises: r4179decans01
Create Date: 2026-12-03 09:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
from app.core.migration_ddl import column_exists, set_lock_timeout, terminate_lock_holders

revision: str = "p2607prvwrk01"
# NOT a constant: must always be the base branch's CURRENT head, re-pointed
# whenever it gains a migration (backend/AGENTS.md > "Database migrations
# (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r4179decans01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "work_items"
_COLUMN = "carries_private_work"


def upgrade() -> None:
    conn = op.get_bind()
    if column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {_COLUMN} BOOLEAN NOT NULL DEFAULT false")


def downgrade() -> None:
    conn = op.get_bind()
    if not column_exists(conn, _TABLE, _COLUMN):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {_COLUMN}")
