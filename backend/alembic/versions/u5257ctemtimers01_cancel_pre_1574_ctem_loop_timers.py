"""cancel the CTEM loop timers armed under the prefixes before #1574

#5257 S8a (no legacy, Sam 13 Dec 2026): the loop's reminder listener heard
``ctem-gate-watch:`` and ``ctem-loop-watch:`` beside ``ctem-loop-reminder:`` so a
timer armed before #1574 was not lost. That filter now hears the current prefix
alone, so every timer still armed under a former prefix is cancelled here, with
its reason, instead of firing unheard. Idempotent: a second pass finds nothing.
Downgrade is a no-op: a cancelled timer is never re-armed.

Revision ID: u5257ctemtimers01
Revises: s5257legcols1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "u5257ctemtimers01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s5257legcols1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Written out: a migration never imports a constant that later releases may change.
FORMER_PREFIXES: tuple[str, ...] = ("ctem-gate-watch:", "ctem-loop-watch:")
OUTCOME = "cancelled: armed under a CTEM loop timer prefix retired by #5257 (re-armed as ctem-loop-reminder)"


def upgrade() -> None:
    op.get_bind().execute(
        sa.text(
            "UPDATE platform_timers SET state = 'cancelled', outcome = :outcome, ended_at = now() "
            "WHERE state = 'armed' AND (correlation_key LIKE :gate OR correlation_key LIKE :loop)"
        ),
        {"outcome": OUTCOME, "gate": f"{FORMER_PREFIXES[0]}%", "loop": f"{FORMER_PREFIXES[1]}%"},
    )


def downgrade() -> None:
    """Nothing to restore: a cancelled timer is never re-armed."""
