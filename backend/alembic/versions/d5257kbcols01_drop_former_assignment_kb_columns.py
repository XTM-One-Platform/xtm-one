"""drop the assignment knowledge-base columns of the first model, no legacy (#5257)

Sam, 13 Dec 2026: no alias, legacy or deprecated path in the release. An assignment's
knowledge-base scope is ``read_knowledge_base_ids`` / ``write_knowledge_base_ids`` over the
agent's per-KB ``knowledge_base_permissions``; the three columns of the first model
(``use_knowledge_bases``, ``write_knowledge_base_enabled``, ``target_knowledge_base_id``)
have not been read at run time since that model shipped, and the API now refuses them.

No row is rewritten: the run-time scope never read these columns, so every stored
assignment keeps the exact access it has today. The drop takes ACCESS EXCLUSIVE on a live
table, so it follows the canonical recipe: same-role lock holders terminated, then a
bounded lock wait (backend/AGENTS.md, "Database migrations (safety)"). Idempotent: a
column already gone is skipped.

Downgrade puts the three columns back with their former defaults (``True``, ``False``,
``NULL``) and the foreign key; the previous release never reads their values at run time.

Revision ID: d5257kbcols01
Revises: n5257legacy01
Create Date: 2026-12-14 10:45:00.000000
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import set_lock_timeout, terminate_lock_holders

revision: str = "d5257kbcols01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "n5257legacy01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

_TABLE = "assignments"
_COLUMNS = ("use_knowledge_bases", "write_knowledge_base_enabled", "target_knowledge_base_id")


def _present(conn) -> set[str]:
    inspector = sa.inspect(conn)
    if not inspector.has_table(_TABLE):
        return set()
    return {c["name"] for c in inspector.get_columns(_TABLE)} & set(_COLUMNS)


def upgrade() -> None:
    conn = op.get_bind()
    present = _present(conn)
    if not present:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    for name in _COLUMNS:
        if name in present:
            op.drop_column(_TABLE, name)
    logger.info("#5257: assignment column(s) %s dropped", ", ".join(sorted(present)))


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        return
    present = _present(conn)
    missing = [name for name in _COLUMNS if name not in present]
    if not missing:
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    if "use_knowledge_bases" in missing:
        op.add_column(
            _TABLE,
            sa.Column("use_knowledge_bases", sa.Boolean(), nullable=False, server_default=sa.true()),
        )
    if "write_knowledge_base_enabled" in missing:
        op.add_column(
            _TABLE,
            sa.Column("write_knowledge_base_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    if "target_knowledge_base_id" in missing:
        op.add_column(
            _TABLE,
            sa.Column(
                "target_knowledge_base_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("knowledge_bases.id", ondelete="SET NULL"),
                nullable=True,
            ),
        )
