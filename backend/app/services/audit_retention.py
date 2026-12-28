# SPDX-License-Identifier: Apache-2.0

"""Audit log retention: the hourly purge of ``audit_logs`` and of the webhook calls past the configured window.

``platform_settings.audit_log_retention_days`` (Settings > Usage and quotas >
Observability, 90 days by default) bounds how long an audit entry is kept.
The inbound webhook calls (``webhook_calls``) and their hourly counts follow the
same setting. The trace maintenance tick (``services/autonomous.py``) calls
:func:`purge_expired_audit_logs`, then :func:`purge_expired_webhook_calls`,
hourly with that setting; an error of one never stops the other.

Deletion runs in batches of ids, each batch its own short transaction, so a
table of hundreds of thousands of rows is never locked for the whole purge and
a first purge after an upgrade does not hold one long transaction. The range
scan rides ``ix_audit_logs_created_at``. The purge is idempotent: a second run
over the same window deletes nothing.

Some rows outlive the window: each user's most recent completed sign-in
(``action = 'login'`` on ``entity_type = 'user'``, the predicate of
``ix_audit_logs_sign_ins``) and, where the login history shows more
(``services/login_history.py``), that many of the sign-ins it lists. The Users page's last login and the Security
Audit's dormant-account check read it, and an account nobody signed in to for
longer than the window would otherwise read as never signed in. So does every
owner transfer of an agent: the daily usage aggregates outlive the window, and a
re-attribution counts past usage for the owner of that time
(``services/agent_ownership.py``).
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.login_history import HISTORY_METHODS

logger = logging.getLogger(__name__)

#: Default window, also the column's server default.
DEFAULT_AUDIT_LOG_RETENTION_DAYS = 90
#: Lower bound: the Security Audit's dormant-account check reads 30 days of sign-ins.
MIN_AUDIT_LOG_RETENTION_DAYS = 30
#: Upper bound: ten years.
MAX_AUDIT_LOG_RETENTION_DAYS = 3650

_BATCH_SIZE = 5000
#: Batches per run: bounds one tick's work; the next tick continues.
_MAX_BATCHES_PER_RUN = 200

# Kept past the window, per user: the ``:keep`` latest sign-ins the login history
# lists, and the latest one of the others. The literal values match the partial
# index ``ix_audit_logs_sign_ins``. ``NOT EXISTS``, not ``NOT IN``: the kept set
# is joined once, where a ``NOT IN`` too large for ``work_mem`` is rescanned per row.
_BATCH_SQL = text(
    """
    SELECT a.id
    FROM audit_logs a
    WHERE a.created_at < :cutoff
      AND NOT (a.action = 'transfer_ownership' AND a.entity_type = 'agent')
      AND NOT EXISTS (
          SELECT 1
          FROM (
              SELECT s.id, s.listed, row_number() OVER (
                  PARTITION BY s.user_id, s.listed ORDER BY s.created_at DESC
              ) AS position
              FROM (
                  SELECT id, user_id, created_at,
                         COALESCE(details ->> 'login_method' = ANY(:methods), false) AS listed
                  FROM audit_logs
                  WHERE action = 'login' AND entity_type = 'user'
              ) AS s
          ) AS ranked
          WHERE ranked.id = a.id AND ranked.position <= CASE WHEN ranked.listed THEN :keep ELSE 1 END
      )
    ORDER BY a.created_at
    LIMIT :batch_size
    """
)

_DELETE_SQL = text("DELETE FROM audit_logs WHERE id = ANY(:ids)")

# ``ctid``: the counts have no id, and a row the writer just changed is left to the next run.
_WEBHOOK_CALLS_SQL = (
    text(
        """
        DELETE FROM webhook_calls WHERE id = ANY(ARRAY(
            SELECT id FROM webhook_calls WHERE received_at < :cutoff ORDER BY received_at LIMIT :batch_size
        ))
        """
    ),
    # An hour is counted until its last call is past the window.
    text(
        """
        DELETE FROM webhook_call_counts WHERE ctid = ANY(ARRAY(
            SELECT ctid FROM webhook_call_counts WHERE hour <= CAST(:cutoff AS timestamptz) - INTERVAL '1 hour'
            ORDER BY hour LIMIT :batch_size
        ))
        """
    ),
)


def audit_log_retention_days(value: int | None) -> int:
    """The effective window for a stored setting: the default when unset, clamped to the bounds."""
    if value is None:
        return DEFAULT_AUDIT_LOG_RETENTION_DAYS
    return max(MIN_AUDIT_LOG_RETENTION_DAYS, min(MAX_AUDIT_LOG_RETENTION_DAYS, int(value)))


def audit_purge_cutoff(retention_days: int, now: datetime | None = None) -> datetime:
    """Entries created before this instant are past the window."""
    return (now or datetime.now(UTC)) - timedelta(days=audit_log_retention_days(retention_days))


async def purge_expired_audit_logs(
    db: AsyncSession, retention_days: int | None, *, keep_sign_ins: int = 1, now: datetime | None = None
) -> int:
    """Delete the audit entries older than *retention_days*, in batches; return the rows deleted.

    Each batch commits on its own. Logs one line with the rows purged, the
    cutoff and the duration when anything was deleted.
    """
    days = audit_log_retention_days(retention_days)
    cutoff = audit_purge_cutoff(days, now)
    started = time.monotonic()
    total = 0
    for _ in range(_MAX_BATCHES_PER_RUN):
        rows = await db.execute(
            _BATCH_SQL,
            {"cutoff": cutoff, "batch_size": _BATCH_SIZE, "keep": keep_sign_ins, "methods": list(HISTORY_METHODS)},
        )
        ids = [row[0] for row in rows.all()]
        if not ids:
            break
        await db.execute(_DELETE_SQL, {"ids": ids})
        await db.commit()
        total += len(ids)
        if len(ids) < _BATCH_SIZE:
            break
    if total:
        logger.info(
            "Audit log retention purge: %d row(s) older than %d day(s) (before %s) deleted in %.2fs",
            total,
            days,
            cutoff.isoformat(),
            time.monotonic() - started,
        )
    return total


async def purge_expired_webhook_calls(
    db: AsyncSession, retention_days: int | None, *, now: datetime | None = None
) -> int:
    """Delete the webhook calls, and the counts of the hours, older than *retention_days*; return the rows deleted.

    In batches that commit on their own, like :func:`purge_expired_audit_logs`.
    """
    days = audit_log_retention_days(retention_days)
    cutoff = audit_purge_cutoff(days, now)
    started = time.monotonic()
    total = 0
    for statement in _WEBHOOK_CALLS_SQL:
        for _ in range(_MAX_BATCHES_PER_RUN):
            result = await db.execute(statement, {"cutoff": cutoff, "batch_size": _BATCH_SIZE})
            deleted = int(result.rowcount)  # type: ignore[attr-defined]
            await db.commit()
            total += deleted
            if deleted < _BATCH_SIZE:
                break
    if total:
        logger.info(
            "Webhook call retention purge: %d row(s) older than %d day(s) (before %s) deleted in %.2fs",
            total,
            days,
            cutoff.isoformat(),
            time.monotonic() - started,
        )
    return total
