"""ctem_signals: the index of the holds on a closed or accepted case to read again (#6703)

A signal held on a case accepted as a risk, or closed by a person's decision, before #6703 may
name devices that case never held. The #6685 pass, which reads the holds of a case closed as not
relevant again once, now reads these too, so its index covers the three reasons.

* ``ix_ctem_signals_case_hold``: ``(coalesce(gate_attempted_at, updated_at))``, those rows only.
  Every hold written since names its rule, so the index only empties.
* ``ix_ctem_signals_settled_hold`` (#6685) is dropped: the new one holds its rows.

Safety contract (backend/AGENTS.md > "Database migrations (safety)"):

* Idempotent - built with ``create_index_in_place`` (``IF NOT EXISTS``, an INVALID residue
  dropped first); the drop is ``IF EXISTS``.
* Lock-safe - the build runs in its own ``autocommit_block``, so its SHARE lock ends with the
  build. It reads the table once, and the decision of its watchlist rows. A failed build is left
  to the model index reconciliation (the index is declared on the model). The drops run under
  the lock_timeout belt.
* Reversible - the downgrade builds the previous index and drops this one.
* No row is written.

Revision ID: a6703casehold1
Revises: s6685settled1
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import create_index_in_place, set_lock_timeout, terminate_lock_holders

revision: str = "a6703casehold1"
# NOT a constant: must always be main's CURRENT head, re-pointed on every rebase
# (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | None = "s6685settled1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "ctem_signals"
_NAME = "ix_ctem_signals_case_hold"
_DEFINITION = (
    "(coalesce(gate_attempted_at, updated_at))"
    " WHERE (state = 'watchlist'"
    " AND ((decision ->> 'reason_code') IN ('settled_not_relevant', 'decided_no_new_fact')"
    " OR ((decision ->> 'reason_code') = 'accepted_risk' AND (decision -> 'reason_params' ->> 'case_id') IS NOT NULL))"
    " AND (decision ->> 'hold_rule') IS NULL)"
)
_PREVIOUS = "ix_ctem_signals_settled_hold"
_PREVIOUS_DEFINITION = (
    "(coalesce(gate_attempted_at, updated_at))"
    " WHERE (state = 'watchlist' AND (decision ->> 'reason_code') = 'settled_not_relevant'"
    " AND (decision ->> 'hold_rule') IS NULL)"
)


def _replace(name: str, definition: str, previous: str) -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(_TABLE):
        # Fresh install: create_all builds the table with the indexes the model declares.
        return
    with op.get_context().autocommit_block():
        create_index_in_place(conn, name, _TABLE, definition)
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    op.execute(sa.text(f"DROP INDEX IF EXISTS {previous}"))


def upgrade() -> None:
    _replace(_NAME, _DEFINITION, _PREVIOUS)


def downgrade() -> None:
    _replace(_PREVIOUS, _PREVIOUS_DEFINITION, _NAME)
