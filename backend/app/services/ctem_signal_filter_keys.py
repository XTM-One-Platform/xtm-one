# SPDX-License-Identifier: Apache-2.0

"""The reason code and the CVE ids a signal is filtered by, kept beside it by the database (#6880).

``ctem_signals.decision`` and ``evidence`` are stored out of the row: up to tens of kilobytes each. A filter on
``decision ->> 'reason_code'``, or a pattern over the evidence text, loaded both of every signal of the organization,
and ran past the statement timeout on a large table. Two small columns answer instead:

- ``reason_code``: ``decision ->> 'reason_code'``; ``NULL`` before a decision, or when PostgreSQL cannot parse it.
- ``named_cves``: every CVE id written anywhere in ``subject_ref``, ``subject_label`` or the evidence text, upper case.
  The search reads it. It is wider than ``ctem_signals.signal_cve_ids``, which the gate decides on and which leaves
  some of them out on purpose (an advisory's CVE, #4125; a display label, #3530).

One ``BEFORE INSERT OR UPDATE OF`` row trigger derives both, so they follow the evidence and the decision whoever
writes them, SQL included. An update that sets none of these columns (a re-sighting's clock) does not run it.

``named_cves`` is ``NULL`` only on a row written before the trigger existed: that row is not filled, and the filters
(``ctem_signals.reason_code_condition``, ``cve_condition``) read its decision and evidence as they always did, so an
answer is right before, during and after the fill. :func:`run_upgrade_repair` fills those rows in the background, in
small transactions, without moving ``updated_at``. There is no marker to keep: with no row left, an index says so.
"""

from __future__ import annotations

import logging
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

TRIGGER_FUNCTION = "ctem_signals_filter_keys"
TRIGGER = "trg_ctem_signals_filter_keys"
#: Rows one transaction of the fill writes: a writer of one of them waits no longer than that.
FILL_BATCH = 200
_LOCK_KEY = "ctem-signal-filter-keys"

#: An id holds at most 19 digits after the year (the CVE record format), which also bounds an index entry; a longer
#: run of digits is no CVE id and is not kept. The match is greedy, so a longer id is never kept as a shorter one.
FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION ctem_signals_filter_keys() RETURNS trigger AS $$
BEGIN
    BEGIN
        NEW.reason_code := NEW.decision ->> 'reason_code';
    EXCEPTION WHEN data_exception THEN
        NEW.reason_code := NULL;
    END;
    NEW.named_cves := ARRAY(
        SELECT DISTINCT upper(named[1])
        FROM regexp_matches(
            concat_ws(chr(10), NEW.subject_ref, NEW.subject_label, CAST(NEW.evidence AS text)),
            'CVE-[0-9]{4}-[0-9]{4,}', 'gi'
        ) AS named
        WHERE length(named[1]) <= 28
        ORDER BY 1
    );
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

TRIGGER_SQL: tuple[str, ...] = (
    f"DROP TRIGGER IF EXISTS {TRIGGER} ON ctem_signals",
    f"CREATE TRIGGER {TRIGGER} BEFORE INSERT OR UPDATE OF"
    " subject_ref, subject_label, evidence, decision, reason_code, named_cves ON ctem_signals"
    f" FOR EACH ROW EXECUTE FUNCTION {TRIGGER_FUNCTION}()",
)

_TRIGGER_PRESENT_SQL = (
    "SELECT EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
    " JOIN pg_namespace n ON n.oid = c.relnamespace"
    " WHERE c.relname = 'ctem_signals' AND NOT t.tgisinternal AND t.tgname = :name"
    " AND n.nspname = ANY(current_schemas(false)))"
)

#: Setting the column runs the trigger, which computes both. A row another session writes is skipped: the trigger
#: fills it there, or the next pass does.
_FILL_SQL = (
    "UPDATE ctem_signals SET named_cves = named_cves WHERE id IN ("
    "SELECT id FROM ctem_signals WHERE named_cves IS NULL AND id > :after"
    " ORDER BY id LIMIT :batch FOR UPDATE SKIP LOCKED) RETURNING id"
)
_BEFORE_ANY_ID = uuid.UUID(int=0)


def trigger_present(conn: sa.Connection) -> bool:
    """Whether the trigger exists on ``ctem_signals`` (a catalog read, no table lock)."""
    return bool(conn.execute(sa.text(_TRIGGER_PRESENT_SQL), {"name": TRIGGER}).scalar())


def install(conn: sa.Connection) -> None:
    """(Re)create the function and the trigger; the caller holds the lock timeout."""
    conn.execute(sa.text(FUNCTION_SQL))
    for statement in TRIGGER_SQL:
        conn.execute(sa.text(statement))


def drop(conn: sa.Connection) -> None:
    """The trigger and its function dropped (the downgrade)."""
    conn.execute(sa.text(TRIGGER_SQL[0]))
    conn.execute(sa.text(f"DROP FUNCTION IF EXISTS {TRIGGER_FUNCTION}()"))


async def fill(db: AsyncSession, *, batch: int = FILL_BATCH) -> int:
    """Fill every row written before the trigger, *batch* a commit, until a whole pass finds none; how many."""
    filled = 0
    # Without the trigger the update would compute nothing and never end.
    while await db.run_sync(lambda session: trigger_present(session.connection())):
        moved = 0
        after = _BEFORE_ANY_ID
        while True:
            statement = sa.text(_FILL_SQL).bindparams(sa.bindparam("after", type_=sa.UUID(as_uuid=True)))
            ids = list((await db.execute(statement, {"after": after, "batch": batch})).scalars())
            await db.commit()
            if not ids:
                break
            moved += len(ids)
            after = max(ids)
        filled += moved
        if not moved:
            break
    return filled


async def run_upgrade_repair() -> int:
    """:func:`fill` on one replica at a time; how many rows it filled. Never raises."""
    from app.core.database import async_session

    filled = 0
    try:
        async with async_session() as lock_db:
            if not await lock_db.scalar(sa.text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _LOCK_KEY}):
                return filled
            try:
                async with async_session() as db:
                    filled = await fill(db)
            finally:
                await lock_db.execute(sa.text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _LOCK_KEY})
        logger.info("CTEM #6880 signal filter keys filled: %s", filled)
    except Exception as exc:
        # The rows left keep the slower read; the next start goes on from them.
        logger.error("CTEM signal filter keys not all filled: %s", format_exception_message(exc))
    return filled
