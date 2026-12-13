"""give version 1 to every skill with content and no version

An evaluation run pins the newest version of each skill it uses and runs a
skill with no version live. Every writer now versions, so this records the
current body of the skills written before as their version 1: from then on a
pinned run and chat start from the same content.

No DDL, so nothing lock-taking. The INSERT runs in bounded batches, each
committed on its own (``autocommit_block``), and ``lock_timeout`` bounds the
wait of each batch. A skill that has a version no longer matches, so a re-run
and an interrupted run resume where they stopped. Fresh installs run
``create_all`` + ``stamp head``: the body never executes there, and the seed
versions the built-in skills it creates.

Revision ID: a3270skver01
Revises: r4093roles01
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT

# revision identifiers, used by Alembic.
revision: str = "a3270skver01"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "r4093roles01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The commit message of the versions this migration writes; the downgrade
#: removes only those.
BACKFILL_MESSAGE = "Initial version (recorded on upgrade)"

_BATCH_SIZE = 500


def backfill_in_batches(conn, batch_size: int = _BATCH_SIZE) -> int:
    """Write version 1 for unversioned skills *batch_size* at a time; returns how many.

    Meant for an autocommit connection, where every statement is its own
    transaction: ``lock_timeout`` is therefore set for the session and put back
    afterwards (``SET LOCAL`` would not outlive the statement).
    """
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    total = 0
    try:
        while True:
            result = conn.execute(
                sa.text(
                    "INSERT INTO skill_versions (id, skill_id, version_number, content, description, "
                    "compatibility, author_id, commit_message, is_locked, created_at) "
                    "SELECT gen_random_uuid(), s.id, 1, s.content, s.description, s.compatibility, "
                    "NULL, CAST(:message AS text), false, now() "
                    "FROM agent_skills s WHERE s.content IS NOT NULL "
                    "AND NOT EXISTS (SELECT 1 FROM skill_versions v WHERE v.skill_id = s.id) "
                    "ORDER BY s.id LIMIT :n "
                    "ON CONFLICT ON CONSTRAINT uq_skill_versions_skill_ver DO NOTHING"
                ),
                {"message": BACKFILL_MESSAGE, "n": batch_size},
            )
            if not result.rowcount:
                return total
            total += result.rowcount
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not (inspector.has_table("agent_skills") and inspector.has_table("skill_versions")):
        return
    with op.get_context().autocommit_block():
        backfill_in_batches(op.get_bind())


def downgrade() -> None:
    # A recorded version 1 that later versions followed stays: removing it
    # would take away a number an evaluation run may have pinned.
    op.execute(
        sa.text(
            "DELETE FROM skill_versions v WHERE v.commit_message = CAST(:message AS text) AND v.version_number = 1 "
            "AND NOT EXISTS (SELECT 1 FROM skill_versions o WHERE o.skill_id = v.skill_id AND o.id <> v.id)"
        ).bindparams(message=BACKFILL_MESSAGE)
    )
