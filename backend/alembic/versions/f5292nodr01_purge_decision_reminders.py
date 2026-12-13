"""work items: purge the decision reminders from every bell and their payload marks

#5292: the platform no longer reminds anyone about a decision already waiting
(the unseen reminder of #2390, the administrators' summary of #2483, the past-due
reminder of #3085). The decision card raised once at filing is the only
notification a decision produces. This migration deletes the reminder entries
already in the bells and the two payload marks the unseen sweep kept on work
items (``_decision_opened_at``, ``_decision_unseen_alerted_at``).

Reminder entries are ``activities`` rows of type ``notification`` whose
``extra_data.notification_source`` is ``work_item_decision_past_due`` (the
past-due reminder), or ``agent`` from "Work items" with a title the unseen
sweep wrote ("A decision waits for your answer: ...", the administrators'
summary "A decision has waited N hours unseen: ..." or "N decisions have waited
N hours with nobody to answer them"). Other ``agent`` notifications are left
alone.

Unparseable rows: ``activities.extra_data`` and ``work_items.payload`` are
``json`` columns, which keep a ``\\u0000`` or lone surrogate escape (or a
number past ``numeric``'s range) verbatim; a ``jsonb`` cast refuses such a row
and the error would abort the statement, and the startup migration with it.
Every cast below sits in a ``CASE`` branch reached only when the stored text
passes the test of ``app.core.json_sql.json_unparseable`` (spelled here: a
migration keeps meaning what it meant on the day it ran; same patterns as
``a2ah2runctx01``). A row the test sets aside is left as it is: it is never
selected, so the batch loop still ends.

Lock profile (backend/AGENTS.md, rule 4): data only, no DDL. Deleted and
updated in batches of 5,000 ids inside an ``autocommit_block`` (each batch
committed on its own) under the session ``lock_timeout``; an interrupted run
resumes where it stopped (a purged row no longer matches).

Downgrade is a no-op: the deleted reminders are not restored (they carried
nothing to decide), and the payload marks drive nothing any more.

Revision ID: f5292nodr01
Revises: n5257legacy01
Create Date: 2026-12-13 12:40:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT

revision: str = "f5292nodr01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "n5257legacy01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BATCH = 5000
PAST_DUE_SOURCE = "work_item_decision_past_due"
UNSEEN_SOURCE = "agent"

#: The patterns of ``app.core.json_sql.json_unparseable``, as of this revision.
_UNREADABLE_PARAMS = {
    "refused_escape": r"\\u(0000|[dD][89a-fA-F])",
    "surrogate_pair": r"\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}",
    "escaped_backslash": "\\\\",
    "out_of_range_number": (
        r"(^|[:,\[])\s*-?([0-9]+(\.[0-9]+)?[eE][+-]?[0-9]{5}"
        r"|([0-9]+\.)?[0-9]{250}[0-9]{250}[0-9]{250}[0-9]{250})"
    ),
}


# The guard of ``app.core.json_sql.when_json_parseable``: a ``CASE``, never an
# ``AND`` (PostgreSQL evaluates the terms of an ``AND`` in any order, a ``CASE``
# branch only when it is reached), false on a row whose text may fail the cast.
_REMINDERS = sa.text(
    "SELECT id FROM activities WHERE activity_type = 'notification' AND extra_data IS NOT NULL AND "
    "(CASE WHEN (CAST(extra_data AS text) ~ CAST(:refused_escape AS text) "
    "AND regexp_replace(replace(CAST(extra_data AS text), :escaped_backslash, '_'), :surrogate_pair, '_', 'g') "
    "~ CAST(:refused_escape AS text)) OR CAST(extra_data AS text) ~ :out_of_range_number THEN false "
    "ELSE (CAST(extra_data AS jsonb) ->> 'notification_source' = :past_due "
    "OR (CAST(extra_data AS jsonb) ->> 'notification_source' = :unseen "
    "AND agent_name = 'Work items' AND ("
    "title LIKE 'A decision waits for your answer:%' "
    "OR title LIKE 'A decision is past its due date:%' "
    "OR title LIKE 'A decision has waited % hours unseen:%' "
    "OR title LIKE '% decisions have waited % hours with nobody to answer them'))) END) "
    "LIMIT :batch"
)

_MARKED = sa.text(
    "SELECT id FROM work_items WHERE payload IS NOT NULL AND "
    "(CASE WHEN (CAST(payload AS text) ~ CAST(:refused_escape AS text) "
    "AND regexp_replace(replace(CAST(payload AS text), :escaped_backslash, '_'), :surrogate_pair, '_', 'g') "
    "~ CAST(:refused_escape AS text)) OR CAST(payload AS text) ~ :out_of_range_number THEN false "
    "ELSE (CAST(payload AS jsonb) ? '_decision_opened_at' "
    "OR CAST(payload AS jsonb) ? '_decision_unseen_alerted_at') END) "
    "LIMIT :batch"
)


def _purge_reminders(conn: sa.Connection) -> None:
    while True:
        ids = [
            row[0]
            for row in conn.execute(
                _REMINDERS,
                {"past_due": PAST_DUE_SOURCE, "unseen": UNSEEN_SOURCE, "batch": BATCH, **_UNREADABLE_PARAMS},
            )
        ]
        if not ids:
            return
        conn.execute(sa.text("DELETE FROM activities WHERE id = ANY(:ids)"), {"ids": ids})


def _strip_marks(conn: sa.Connection) -> None:
    while True:
        ids = [row[0] for row in conn.execute(_MARKED, {"batch": BATCH, **_UNREADABLE_PARAMS})]
        if not ids:
            return
        # Only ids _MARKED selected, so every payload here casts.
        conn.execute(
            sa.text(
                "UPDATE work_items SET payload = CAST("
                "CAST(payload AS jsonb) - '_decision_opened_at' - '_decision_unseen_alerted_at' AS json) "
                "WHERE id = ANY(:ids)"
            ),
            {"ids": ids},
        )


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    activities, work_items = inspector.has_table("activities"), inspector.has_table("work_items")
    with op.get_context().autocommit_block():
        conn = op.get_bind()
        previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
        try:
            if activities:
                _purge_reminders(conn)
            if work_items:
                _strip_marks(conn)
        finally:
            conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})


def downgrade() -> None:
    # Nothing to restore: the reminders carried nothing to decide and the marks drive nothing.
    pass
