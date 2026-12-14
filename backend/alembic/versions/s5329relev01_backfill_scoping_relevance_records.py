"""backfill the relevance record of each CTEM case's newest scoping verdict

#5329: the case header read its scoping score and bar from the wording of the newest
``Verdict scoping:`` note (first ``score N`` / ``bar N`` anywhere), so "scores 44 against
a bar of 50" gave no score and "PIR score 13 ... relevance score 46" gave 13. From this
release the header reads a ``relevance`` event (``evidence`` the analyst's figures as
JSON) written with the note, at its instant, and never the note's words.

This migration writes that event once for the newest scoping note of every case that has
none, from the note as written, with a parser anchored on the relevance wording that never
takes a PIR figure. A note it cannot read with certainty (no relevance score, or no bar)
gets no event: the header then shows no figure rather than one from another scale. The
parser lives here alone, frozen: no runtime code reads a figure from a note.

Data only, no DDL: it runs in an ``autocommit_block``, one batch of at most ``BATCH`` notes
per commit, under the session ``lock_timeout`` (backend/AGENTS.md, rule 4). Idempotent: a
case whose newest note already has its record is skipped. Downgrade deletes nothing: a
record is the figure the header shows, whoever wrote it.

Revision ID: s5329relev01
Revises: u5257dashviews01
Create Date: 2026-12-13 16:20:00.000000
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT

revision: str = "s5329relev01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "u5257dashviews01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: Notes one batch reads, each batch committed on its own (rule 4).
BATCH = 5000
#: Written out: a migration never imports a pattern later releases may change.
_VERDICT = re.compile(r"verdict\s+scoping\s*:\s*`?\s*(proven not affected|proven affected|unproven)", re.I)
_NUMBER = r"(\d+(?:\.\d+)?)"
#: "score 44", "scores 44", "scored 44", "score is 46", "score of 44", "score: 44", "score = 44".
_SCORE = re.compile(r"\b(?:(relevance)\s+)?(?:(pir)\s+)?scor(?:e|es|ed)\b\s*(?:is\s+|of\s+|[:=]\s*)?" + _NUMBER, re.I)
_BAR = re.compile(r"\bbar\b\s*(?:is\s+|of\s+|[:=]\s*)?" + _NUMBER, re.I)
_PIR_BEFORE = re.compile(r"\bpir\b[^.;,\d]{0,20}$", re.I)


def _number(text: str) -> int | float | None:
    value = float(text)
    if not 0 <= value <= 100:
        return None
    return int(value) if value.is_integer() else value


def figures(note: str | None) -> dict[str, Any] | None:
    """The relevance score and bar *note* states, ``None`` unless both read with certainty (pure).

    The score is the one named "relevance score" when the note names one, else the first score
    that is not a PIR score. The bar is the first one after that score that is not a PIR bar.
    """
    text = note or ""
    if not _VERDICT.search(text):
        return None
    scores = [m for m in _SCORE.finditer(text) if not m.group(2) and not _PIR_BEFORE.search(text[: m.start()])]
    named = [m for m in scores if m.group(1)]
    candidates = named or scores
    if not candidates:
        return None
    chosen = candidates[0]
    bars = [
        m for m in _BAR.finditer(text, chosen.end()) if not _PIR_BEFORE.search(text[max(0, m.start() - 24) : m.start()])
    ]
    score = _number(chosen.group(3))
    bar = _number(bars[0].group(1)) if bars else None
    if score is None or bar is None:
        return None
    return {"bar": bar, "pir_bar": None, "pir_score": None, "relevant": None, "score": score}


#: One batch of scoping notes after a cursor, newest first per case.
_NOTES = sa.text(
    """
    SELECT id, case_id, at, reason FROM ctem_case_events
     WHERE kind = 'note' AND reason ILIKE '%verdict scoping%' AND id > :after
     ORDER BY id
     LIMIT :batch
    """
)
_HAS_RECORD = sa.text(
    "SELECT 1 FROM ctem_case_events WHERE case_id = :case_id AND kind = 'relevance' AND at = :at LIMIT 1"
)
_INSERT = sa.text(
    "INSERT INTO ctem_case_events (id, case_id, at, actor, kind, evidence) "
    "VALUES (:id, :case_id, :at, 'system', 'relevance', :evidence)"
)


def _newest_notes(conn: sa.engine.Connection) -> dict[Any, Any]:
    """The newest scoping note of each case, read in id batches."""
    newest: dict[Any, Any] = {}
    after = uuid.UUID(int=0)
    while True:
        rows = conn.execute(_NOTES, {"after": after, "batch": BATCH}).fetchall()
        if not rows:
            return newest
        for row in rows:
            if not _VERDICT.search(row.reason or ""):
                continue
            held = newest.get(row.case_id)
            if held is None or row.at > held.at:
                newest[row.case_id] = row
        after = rows[-1].id


def upgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table("ctem_case_events"):
        return
    with op.get_context().autocommit_block():
        batch_conn = op.get_bind()
        previous = batch_conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
        batch_conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
        written = 0
        try:
            pending: list[dict[str, Any]] = []
            for row in _newest_notes(batch_conn).values():
                record = figures(row.reason)
                if record is None:
                    continue
                if batch_conn.execute(_HAS_RECORD, {"case_id": row.case_id, "at": row.at}).scalar():
                    continue
                pending.append(
                    {
                        "id": uuid.uuid4(),
                        "case_id": row.case_id,
                        "at": row.at,
                        "evidence": json.dumps(record, sort_keys=True),
                    }
                )
                if len(pending) >= BATCH:
                    batch_conn.execute(_INSERT, pending)
                    written += len(pending)
                    pending = []
            if pending:
                batch_conn.execute(_INSERT, pending)
                written += len(pending)
        finally:
            batch_conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
        logger.info("#5329: a relevance record written for %s CTEM case(s)", written)


def downgrade() -> None:
    """No-op: a record is the figure the header shows; nothing reads it on an older release."""
