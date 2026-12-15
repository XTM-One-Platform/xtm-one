"""ctem_signal_inbox: the claim index of the other-kinds lane (#4973)

During a bulk OpenCTI import (about 290k relationship creates of an NVD import),
OpenAEV deliveries waited about 10 h in the signal inbox: past the fresh window
they competed only by age with every older OpenCTI create. The claim now reserves
a share of each batch to the deliveries that are not OpenCTI creates, oldest
first. This partial index, ``(attempts, created_at) WHERE dead_lettered_at IS
NULL AND (provider <> 'opencti' OR event_key <> 'create')``, is the order that
lane reads, on its rows only, so its head is read without walking the bulk.

Built in place (``create_index_in_place``, a performance index: bounded, and
built by ``_ensure_model_indexes`` after the upgrade if the build times out),
never ``CONCURRENTLY``, which hung a rollout under the migration lock.

Revision ID: s4973inboxlane1
Revises: s4972gateclk01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (create_index_in_place, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "s4973inboxlane1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s4972gateclk01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signal_inbox"
_INDEX = "ix_ctem_signal_inbox_claim_other"
_DEFINITION = (
    "(attempts, created_at) WHERE dead_lettered_at IS NULL AND (provider <> 'opencti' OR event_key <> 'create')"
)


def _has_table(conn) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": _TABLE},
        ).scalar()
    )


def _has_index(conn) -> bool:
    return bool(
        conn.execute(
            sa.text("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = :i"),
            {"i": _INDEX},
        ).scalar()
    )


def upgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn) or _has_index(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    with op.get_context().autocommit_block():
        create_index_in_place(conn, _INDEX, _TABLE, _DEFINITION)


def downgrade() -> None:
    conn = op.get_bind()
    if not _has_table(conn) or not _has_index(conn):
        return
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")
