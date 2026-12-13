"""backfill the relevance record of scoping verdicts the first backfill could not read

#5329 reopened: ``s5329relev01`` wrote the ``relevance`` record of each case's newest
``Verdict scoping:`` note only when its parser read "score" directly followed by the number.
Two wordings the Loop writes were left with no record, so the case header still showed no
figure: "rescored at 44, under the bar of 50" (a ``re`` prefix and an ``at``) and "scored
HackBrowserData 44 against the bar of 50" (the threat's name between the verb and the number).

This migration runs the same backfill once more with a parser that also reads those wordings:
``re``-prefixed verbs, and between the verb and the number at most one threat name (a word
written with a capital, "HackBrowserData", "APT28") and one connector ("at", "is", "of",
"to"). A move between two figures ("rescored from 48 to 44", "rescored 48 to 44") reads no
score: the note gets no record rather than the figure the score moved from. The rest is
unchanged: the relevance score is the one named "relevance score" when the note names one,
else the first one that is not a PIR score; the bar is the first non-PIR bar after it; a note
read without certainty (no score, no bar, a figure out of 0 to 100) gets no record. A case
whose newest scoping note already has its record is skipped, so ``s5329relev01`` records and
the Loop's own records are never touched. ``s5329relev01`` is applied and left as it is.

Data only, no DDL: it runs in an ``autocommit_block``, one batch of at most ``BATCH`` notes
per read and per insert, under the session ``lock_timeout`` (backend/AGENTS.md, rule 4).
Downgrade deletes nothing: a record is the figure the header shows, whoever wrote it.

Revision ID: t5329relev02
Revises: s5329relev01
Create Date: 2026-12-13 17:45:00.000000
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

revision: str = "t5329relev02"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s5329relev01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: Notes one batch reads, each batch committed on its own (rule 4).
BATCH = 5000
#: Written out: a migration never imports a pattern later releases may change.
_VERDICT = re.compile(r"verdict\s+scoping\s*:\s*`?\s*(proven not affected|proven affected|unproven)", re.I)
_NUMBER = r"(\d+(?:\.\d+)?)(?![\w])"
#: Between the verb and the number: at most one threat name (a capitalised word such as
#: "HackBrowserData" or "APT28", never "bar") then at most one connector ("at", "is", "of",
#: "to"): "scored X 44", "rescored at 44". Never any other word, so "rescored from 48 to 44"
#: or "score rose from 40 to 44" reads no score.
_GAP = r"(?:\s+(?!bar\b)(?-i:[A-Z])[\w-]*(?![\w-]))?(?:\s+(?:at|is|of|to)\b)?"
#: A figure followed by another one it moved to ("48 to 44", "48 -> 44"): not a score.
_MOVED_TO = re.compile(r"\s*(?:to|->|\u2192)\s*\d", re.I)
#: "score 44", "scores 44", "scored 44", "rescored at 44", "re-scored 44", "score is 46",
#: "score of 44", "score: 44", "scored HackBrowserData 44".
_SCORE = re.compile(
    r"\b(?:(relevance)\s+)?(?:(pir)\s+)?(?:re-?)?scor(?:e|es|ed)\b" + _GAP + r"(?:\s*[:=]\s*|\s+)" + _NUMBER,
    re.I,
)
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
    if _MOVED_TO.match(text, chosen.end()):
        return None
    bars = [
        m for m in _BAR.finditer(text, chosen.end()) if not _PIR_BEFORE.search(text[max(0, m.start() - 24) : m.start()])
    ]
    score = _number(chosen.group(3))
    bar = _number(bars[0].group(1)) if bars else None
    if score is None or bar is None:
        return None
    return {"bar": bar, "pir_bar": None, "pir_score": None, "relevant": None, "score": score}


#: One batch of scoping notes after a cursor.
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
        logger.info("#5329 reopen: a relevance record written for %s CTEM case(s)", written)


def downgrade() -> None:
    """No-op: a record is the figure the header shows; nothing reads it on an older release."""
