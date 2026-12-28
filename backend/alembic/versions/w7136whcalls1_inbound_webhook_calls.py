"""Inbound webhook calls, beside the audit log

Adds ``webhook_calls`` (one row per call kept one by one) and
``webhook_call_counts`` (every call, counted per hour). The columns mirror
``app/models/webhook_call.py``: a fresh install runs ``create_all`` + ``stamp
head`` while an existing install runs this body, and the two must converge.

**Lock safety.** Both tables are new and reference no other: nothing in use is
locked, and the indexes are created on empty tables in the same transaction.

Revision ID: w7136whcalls1
Revises: s7088storedby1
Create Date: 2026-12-28 13:10:00.000000
"""

from collections.abc import Sequence

from alembic import op
from app.core.migration_ddl import set_lock_timeout

revision: str = "w7136whcalls1"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s7088storedby1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS webhook_calls (
            id UUID PRIMARY KEY,
            received_at TIMESTAMPTZ NOT NULL,
            route TEXT NOT NULL,
            target TEXT NOT NULL,
            provider TEXT NOT NULL,
            event TEXT NOT NULL,
            address TEXT NOT NULL,
            user_agent TEXT NOT NULL,
            size BIGINT,
            verdict TEXT NOT NULL,
            proofs TEXT[] NOT NULL,
            reason_code TEXT NOT NULL,
            reason TEXT NOT NULL,
            outcome TEXT NOT NULL,
            runs UUID[] NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_webhook_calls_received_at ON webhook_calls (received_at, id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_webhook_calls_runs ON webhook_calls USING gin (runs) WHERE runs <> '{}'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS webhook_call_counts (
            hour TIMESTAMPTZ NOT NULL,
            verdict TEXT NOT NULL,
            outcome TEXT NOT NULL,
            provider TEXT NOT NULL,
            target TEXT NOT NULL,
            address TEXT NOT NULL,
            calls BIGINT NOT NULL,
            kept BIGINT NOT NULL,
            PRIMARY KEY (hour, verdict, outcome, provider, target, address)
        )
        """
    )


def downgrade() -> None:
    set_lock_timeout(op.get_bind())
    op.execute("DROP TABLE IF EXISTS webhook_call_counts")
    op.execute("DROP TABLE IF EXISTS webhook_calls")
