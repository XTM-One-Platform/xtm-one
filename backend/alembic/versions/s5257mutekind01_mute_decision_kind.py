"""linked phones: a muted former decision kind becomes ``decision``

#5257 (no legacy in the release): the notification kinds ``hitl``,
``flow_hitl`` and ``work_item_waiting`` were read for one release as aliases
of ``decision`` (#842 S4), so a phone that muted one kept every human gate of
that source muted. The aliases are gone: this migration rewrites each
``mobile_devices.muted_kinds`` list that names a former kind, the former kinds
replaced by ``decision``, the list kept sorted and without duplicates. A phone
that muted any one of them now mutes every decision, the closest meaning the
one kind can hold.

Lock profile: no DDL. The rewrite runs in an ``autocommit_block`` (rule 4: no
unbounded ``UPDATE`` in the migration transaction), each batch one ``UPDATE``
of at most ``BATCH`` rows committed on its own under the session
``lock_timeout``. An interrupted run resumes where it stopped: a rewritten row
no longer names a former kind.

Downgrade does nothing: ``decision`` was already a valid kind before.

Revision ID: s5257mutekind01
Revises: f5230cwes01
Create Date: 2026-12-13 09:40:00.000000
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT

revision: str = "s5257mutekind01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "f5230cwes01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: Written out: a migration never imports a constant later releases may change.
FORMER_KINDS = ("hitl", "flow_hitl", "work_item_waiting")
DECISION = "decision"
#: Rows one batch rewrites, each batch committed on its own (rule 4).
BATCH = 5000

#: One batch: the rows still naming a former kind; a rewritten row names none, so the loop ends.
REWRITE = sa.text(
    """
    UPDATE mobile_devices AS d
       SET muted_kinds = (
           SELECT coalesce(json_agg(DISTINCT s.kind ORDER BY s.kind), '[]'::json)
             FROM (
                 SELECT CASE WHEN v = ANY(CAST(:former AS text[])) THEN CAST(:decision AS text) ELSE v END AS kind
                   FROM json_array_elements_text(d.muted_kinds) AS v
             ) AS s
       )
     WHERE d.id IN (
         SELECT c.id FROM mobile_devices AS c
          WHERE json_typeof(c.muted_kinds) = 'array'
            AND EXISTS (
                SELECT 1 FROM json_array_elements_text(c.muted_kinds) AS e WHERE e = ANY(CAST(:former AS text[]))
            )
          LIMIT :batch
     )
    """
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        conn = op.get_bind()
        previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
        total = 0
        try:
            while True:
                updated = conn.execute(
                    REWRITE, {"former": list(FORMER_KINDS), "decision": DECISION, "batch": BATCH}
                ).rowcount
                if not updated:
                    break
                total += updated
        finally:
            conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
        logger.info("#5257: %s linked phone(s) muted a former decision kind, now muting decision", total)


def downgrade() -> None:
    """Nothing to undo: ``decision`` was a valid kind before this revision."""
