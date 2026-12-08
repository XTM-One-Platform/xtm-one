"""repair work item decisions recorded cancelled while a person answered them (#4179)

``answer_work_item`` stores ``payload.answer`` and clears ``needs_human`` in one
transaction, but a query between the two writes autoflushed the payload first:
the commit's flush saw no payload change and the ``before_flush`` hook of
``decision_hooks`` closed the decision as ``cancelled`` with the reason "no
longer waiting for a person" instead of ``answered``. The hook now reads the
answer's own time against the open decision's; this revision repairs the rows
left behind.

A row is repaired when all hold: a ``work_item`` decision, ``cancelled``, whose
``cancelled`` event says "no longer waiting for a person"; its work item carries
``payload.answer`` stamped (``answered_at``) at or after the decision's asking
time, at or before that cancellation and at most five minutes before it (the
same answer write; a later decision's answer or an older keep-waiting answer
never matches); the answer is applied (no ``not_applied`` mark) and its option
is not a keep-waiting option of the decision's ask. It becomes ``answered``
with the answer's option, label and text and its time; ``answered_by`` only
when the stored ``answered_by`` is the id of an existing user (the answer
path stores a name); the surface is unknown. An ``answered`` event marked
``repaired`` is added; the ``cancelled`` event stays as history.

The rows are read and parsed in Python (no cast of a JSON column in SQL: one
malformed value never aborts the statement) and updated by id. Bounded
(backend/AGENTS.md, migrations rule 4): only cancelled work item decisions
with that exact reason whose item payload carries a stamped answer are read,
in pages of ``_PAGE`` rows keyed by decision id, so the memory held is one
page whatever the number of plain cancellations. Idempotent: a repaired row
is no longer ``cancelled``.

Downgrade is a no-op: turning a recorded answer back into a cancellation would
restore the defect this repairs.

Revision ID: r4179decans01
Revises: r4164livever01
"""

import json
import logging
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa

from alembic import op

revision: str = "r4179decans01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "r4164livever01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: The reason the hook wrote at this revision (spelled as a literal: a migration
#: keeps meaning what it meant on the day it ran).
_REASON = "no longer waiting for a person"
_WINDOW = timedelta(minutes=5)
_PAGE = 500


def _loads(raw: Any) -> Any:
    if raw is None or isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _aware(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def repaired_answer(
    payload: Any, ask: Any, asked_at: Any, cancelled_at: Any
) -> tuple[dict[str, Any], datetime, str | None] | None:
    """(answer kept on the decision, answered_at, answered_by text) when the row was a lost answer (pure)."""
    parsed = _loads(payload)
    answer = parsed.get("answer") if isinstance(parsed, dict) else None
    if not isinstance(answer, dict) or answer.get("not_applied"):
        return None
    stamped, opened, closed = _aware(answer.get("answered_at")), _aware(asked_at), _aware(cancelled_at)
    if stamped is None or opened is None or closed is None:
        return None
    if not (opened <= stamped <= closed and closed - stamped <= _WINDOW):
        return None
    option = str(answer.get("option") or "").casefold()
    parsed_ask = _loads(ask)
    options = parsed_ask.get("options") if isinstance(parsed_ask, dict) else None
    for choice in options if isinstance(options, list) else []:
        if (
            isinstance(choice, dict)
            and choice.get("keeps_waiting") is True
            and option
            and str(choice.get("key") or "").casefold() == option
        ):
            return None
    kept = {k: answer[k] for k in ("option", "label", "text") if answer.get(k)}
    if not kept:
        return None
    by = answer.get("answered_by")
    return kept, stamped, str(by) if by else None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not all(inspector.has_table(t) for t in ("decisions", "decision_events", "work_items", "users")):
        return
    repaired = 0
    for decision_id, ask, asked_at, cancelled_at, payload in _candidates(conn):
        found = repaired_answer(payload, ask, asked_at, cancelled_at)
        if found is None:
            continue
        kept, answered_at, by = found
        actor: uuid.UUID | None = None
        try:
            actor = uuid.UUID(by) if by else None
        except ValueError:
            actor = None
        if (
            actor is not None
            and conn.execute(sa.text("SELECT 1 FROM users WHERE id = :id"), {"id": actor}).first() is None
        ):
            actor = None
        done = conn.execute(
            sa.text(
                """
                UPDATE decisions
                SET status = 'answered', answer = CAST(:answer AS json), answered_at = :answered_at,
                    answered_by = :actor, updated_at = NOW()
                WHERE id = :id AND status = 'cancelled'
                """
            ),
            {"answer": json.dumps(kept), "answered_at": answered_at, "actor": actor, "id": decision_id},
        ).rowcount
        if not done:
            continue
        conn.execute(
            sa.text(
                """
                INSERT INTO decision_events (id, decision_id, event, actor_id, surface, detail, created_at)
                VALUES (:eid, :id, 'answered', :actor, NULL, CAST(:detail AS json), NOW())
                """
            ),
            {
                "eid": uuid.uuid4(),
                "id": decision_id,
                "actor": actor,
                "detail": json.dumps({**kept, "repaired": "#4179"}),
            },
        )
        repaired += 1
    logger.info("r4179decans01: %d work item decision(s) repaired from cancelled to answered", repaired)


def _candidates(conn: sa.Connection) -> Iterator[Any]:
    """Cancelled work item decisions with the hook's reason whose item holds a stamped answer, paged by id."""
    query = sa.text(
        """
        SELECT d.id, d.ask::text, d.created_at, e.created_at, w.payload::text
        FROM decisions d
        JOIN decision_events e ON e.decision_id = d.id AND e.event = 'cancelled'
        JOIN work_items w ON w.id = d.source_id
        WHERE d.source_type = 'work_item'
          AND d.status = 'cancelled'
          AND e.detail::text LIKE :reason
          AND w.payload::text LIKE :stamped
          AND (CAST(:after AS uuid) IS NULL OR d.id > CAST(:after AS uuid))
        ORDER BY d.id
        LIMIT :page
        """
    )
    after: uuid.UUID | None = None
    while True:
        page = conn.execute(
            query,
            {"reason": f"%{_REASON}%", "stamped": '%"answered_at"%', "after": after, "page": _PAGE},
        ).all()
        yield from page
        if len(page) < _PAGE:
            return
        after = page[-1][0]


def downgrade() -> None:
    # Nothing to undo: see the module docstring.
    return None
