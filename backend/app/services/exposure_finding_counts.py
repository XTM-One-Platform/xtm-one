# SPDX-License-Identifier: Apache-2.0

"""The exposure findings counts kept on write (#6248): the by-day chart and the Sources intake read them.

``findings_by_day`` and ``intake_counts`` (``services/exposure_findings``) used to group the whole
``exposure_findings`` table of the organization on every page load; at production size the two statements ran
past the statement timeout and answered 500. They now read ``exposure_finding_counts``, one row per
organization, metric, UTC day, kind, provider and integration, kept exact by row triggers on
``exposure_findings``:

- ``first_seen``: every finding on the UTC day it was first seen; ``closed`` counts those no longer open.
- ``open_seen``: the open findings on an asset (``exposure_findings.on_an_asset``) on the UTC day they were
  last seen, with the latest sighting the row was given (a delete never lowers it: it stays within that day).

A trigger subtracts a row's old contribution and adds its new one on every insert, delete and update of a
column the counts read (an update of an unrelated column, the hourly sighting of the same day included, writes
nothing here).

:func:`rebuild` recomputes every count from a snapshot taken under a brief lock, so the counts are exact
whatever changed while it ran: the triggers are (re)created and the counts emptied under ``SHARE ROW
EXCLUSIVE`` on ``exposure_findings``, the snapshot of that moment is exported to a second session that
reads the aggregate, the lock is released at once, and the aggregate is added to the deltas the triggers
wrote meanwhile. The migration runs it once; the startup schema pass runs it when a trigger is missing.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import sqlalchemy as sa

logger = logging.getLogger(__name__)

TABLE = "exposure_finding_counts"
METRIC_FIRST_SEEN = "first_seen"
METRIC_OPEN_SEEN = "open_seen"

#: The function that adds one row's contribution, and the trigger function that calls it.
ADD_FUNCTION = "exposure_finding_counts_add"
TRIGGER_FUNCTION = "exposure_finding_counts_apply"
#: The three row triggers on ``exposure_findings``.
TRIGGERS: tuple[str, ...] = (
    "trg_exposure_finding_counts_insert",
    "trg_exposure_finding_counts_update",
    "trg_exposure_finding_counts_delete",
)

#: The clause of ``exposure_findings.on_an_asset`` (#5820), in SQL over a row's values.
_ON_AN_ASSET = "(aid IS NOT NULL OR upper(akey) NOT LIKE 'CVE-%')"

ADD_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION {ADD_FUNCTION}(
    org uuid, k varchar, prov varchar, iid varchar, st varchar, aid uuid, akey varchar,
    fs timestamptz, ls timestamptz, n integer
) RETURNS void AS $$
BEGIN
    INSERT INTO {TABLE} AS c (organization_id, metric, day, kind, source_provider, integration_id, findings, closed)
    VALUES (org, '{METRIC_FIRST_SEEN}', (fs AT TIME ZONE 'UTC')::date, k, prov, iid, n,
            CASE WHEN st <> 'open' THEN n ELSE 0 END)
    ON CONFLICT (organization_id, metric, day, kind, source_provider, integration_id)
    DO UPDATE SET findings = c.findings + EXCLUDED.findings, closed = c.closed + EXCLUDED.closed;
    IF st = 'open' AND {_ON_AN_ASSET} THEN
        INSERT INTO {TABLE} AS c (organization_id, metric, day, kind, source_provider, integration_id, findings, closed,
                                  last_seen_at)
        VALUES (org, '{METRIC_OPEN_SEEN}', (ls AT TIME ZONE 'UTC')::date, k, prov, iid, n, 0,
                CASE WHEN n > 0 THEN ls END)
        ON CONFLICT (organization_id, metric, day, kind, source_provider, integration_id)
        DO UPDATE SET findings = c.findings + EXCLUDED.findings,
                      last_seen_at = GREATEST(c.last_seen_at, EXCLUDED.last_seen_at);
    END IF;
END;
$$ LANGUAGE plpgsql;
"""  # noqa: S608 - constant SQL, module constants only

TRIGGER_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION {TRIGGER_FUNCTION}() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'UPDATE' OR TG_OP = 'DELETE' THEN
        PERFORM {ADD_FUNCTION}(OLD.organization_id, OLD.kind, OLD.source_provider, OLD.integration_id, OLD.state,
                               OLD.asset_id, OLD.asset_key, OLD.first_seen_at, OLD.last_seen_at, -1);
    END IF;
    IF TG_OP = 'UPDATE' OR TG_OP = 'INSERT' THEN
        PERFORM {ADD_FUNCTION}(NEW.organization_id, NEW.kind, NEW.source_provider, NEW.integration_id, NEW.state,
                               NEW.asset_id, NEW.asset_key, NEW.first_seen_at, NEW.last_seen_at, 1);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""

#: An update moves a count only when a column the counts read changes (a sighting the same UTC day does not).
_UPDATE_WHEN = (
    "OLD.organization_id IS DISTINCT FROM NEW.organization_id"
    " OR OLD.kind IS DISTINCT FROM NEW.kind"
    " OR OLD.source_provider IS DISTINCT FROM NEW.source_provider"
    " OR OLD.integration_id IS DISTINCT FROM NEW.integration_id"
    " OR OLD.state IS DISTINCT FROM NEW.state"
    " OR (OLD.asset_id IS NULL) IS DISTINCT FROM (NEW.asset_id IS NULL)"
    " OR OLD.asset_key IS DISTINCT FROM NEW.asset_key"
    " OR (OLD.first_seen_at AT TIME ZONE 'UTC')::date IS DISTINCT FROM (NEW.first_seen_at AT TIME ZONE 'UTC')::date"
    " OR (OLD.last_seen_at AT TIME ZONE 'UTC')::date IS DISTINCT FROM (NEW.last_seen_at AT TIME ZONE 'UTC')::date"
)

TRIGGER_SQL: tuple[str, ...] = (
    f"DROP TRIGGER IF EXISTS {TRIGGERS[0]} ON exposure_findings",
    f"CREATE TRIGGER {TRIGGERS[0]} AFTER INSERT ON exposure_findings"
    f" FOR EACH ROW EXECUTE FUNCTION {TRIGGER_FUNCTION}()",
    f"DROP TRIGGER IF EXISTS {TRIGGERS[1]} ON exposure_findings",
    f"CREATE TRIGGER {TRIGGERS[1]} AFTER UPDATE ON exposure_findings"
    f" FOR EACH ROW WHEN ({_UPDATE_WHEN}) EXECUTE FUNCTION {TRIGGER_FUNCTION}()",
    f"DROP TRIGGER IF EXISTS {TRIGGERS[2]} ON exposure_findings",
    f"CREATE TRIGGER {TRIGGERS[2]} AFTER DELETE ON exposure_findings"
    f" FOR EACH ROW EXECUTE FUNCTION {TRIGGER_FUNCTION}()",
)

DROP_SQL: tuple[str, ...] = (
    *(f"DROP TRIGGER IF EXISTS {name} ON exposure_findings" for name in TRIGGERS),
    f"DROP FUNCTION IF EXISTS {TRIGGER_FUNCTION}()",
    f"DROP FUNCTION IF EXISTS {ADD_FUNCTION}(uuid, varchar, varchar, varchar, varchar, uuid, varchar,"
    " timestamptz, timestamptz, integer)",
)

#: The aggregate a rebuild reads from its snapshot, one query per metric.
_AGGREGATE_SQL: tuple[str, ...] = (
    "SELECT organization_id, CAST(:metric_first AS varchar), (first_seen_at AT TIME ZONE 'UTC')::date, kind,"
    " source_provider, integration_id, count(*), count(*) FILTER (WHERE state <> 'open'), NULL::timestamptz"
    " FROM exposure_findings GROUP BY 1, 3, 4, 5, 6",
    "SELECT organization_id, CAST(:metric_open AS varchar), (last_seen_at AT TIME ZONE 'UTC')::date, kind,"
    " source_provider, integration_id, count(*), 0, max(last_seen_at)"
    " FROM exposure_findings"
    " WHERE state = 'open' AND (asset_id IS NOT NULL OR upper(asset_key) NOT LIKE 'CVE-%')"
    " GROUP BY 1, 3, 4, 5, 6",
)

_ADD_ROWS_SQL = (
    f"INSERT INTO {TABLE} AS c (organization_id, metric, day, kind, source_provider, integration_id, findings, closed,"  # noqa: S608 - constant SQL
    " last_seen_at) VALUES (:org, :metric, :day, :kind, :provider, :iid, :findings, :closed, :last_seen_at)"
    " ON CONFLICT (organization_id, metric, day, kind, source_provider, integration_id)"
    " DO UPDATE SET findings = c.findings + EXCLUDED.findings, closed = c.closed + EXCLUDED.closed,"
    " last_seen_at = GREATEST(c.last_seen_at, EXCLUDED.last_seen_at)"
)

_TRIGGERS_PRESENT_SQL = (
    "SELECT count(DISTINCT t.tgname) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
    " JOIN pg_namespace n ON n.oid = c.relnamespace"
    " WHERE c.relname = 'exposure_findings' AND NOT t.tgisinternal AND t.tgname = ANY(:names)"
    " AND n.nspname = ANY(current_schemas(false))"
)

_SNAPSHOT_ID = re.compile(r"^[0-9A-F]+-[0-9A-F]+(-[0-9A-F]+)?$")
#: The rows added per statement once the snapshot was read.
_ADD_BATCH = 1000
#: The lock wait of the rebuild's brief lock (a lock timeout is retried by the migration runner).
LOCK_TIMEOUT = "5s"
#: The aggregate read of a rebuild holds no lock, only its snapshot: bounded, not the request timeout.
AGGREGATE_TIMEOUT = "15min"


def triggers_present(conn: sa.Connection) -> bool:
    """Whether the three count triggers exist on ``exposure_findings`` (a catalog read, no table lock)."""
    found = conn.execute(sa.text(_TRIGGERS_PRESENT_SQL), {"names": list(TRIGGERS)}).scalar()
    return int(found or 0) == len(TRIGGERS)


def _install(conn: sa.Connection) -> None:
    conn.execute(sa.text(ADD_FUNCTION_SQL))
    conn.execute(sa.text(TRIGGER_FUNCTION_SQL))
    for statement in TRIGGER_SQL:
        conn.execute(sa.text(statement))


def rebuild(engine: sa.Engine, *, before_lock: Any = None) -> int:
    """(Re)create the triggers and recompute every count, exact whatever is written meanwhile; the rows added.

    Session A, REPEATABLE READ: ``LOCK TABLE exposure_findings IN SHARE ROW EXCLUSIVE MODE`` before any query (so
    its snapshot is taken under the lock), the counts emptied, the triggers installed, the snapshot exported.
    Session B imports that snapshot before A commits; A commits at once (the writers wait only that long). B reads
    the aggregate of the snapshot, the state the triggers start from, and session C adds it to the counts, on top
    of the deltas the triggers wrote since. *before_lock* (a callable taking A's connection) runs first in A, e.g.
    the migration's ``terminate_lock_holders``.
    """
    rows: list[dict[str, Any]] = []
    with engine.connect() as a, engine.connect() as b:
        a.execution_options(isolation_level="REPEATABLE READ")
        b.execution_options(isolation_level="REPEATABLE READ")
        if before_lock is not None:
            before_lock(a)
            a.commit()
        tx_a = a.begin()
        try:
            a.execute(sa.text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            a.execute(sa.text("LOCK TABLE exposure_findings IN SHARE ROW EXCLUSIVE MODE"))
            a.execute(sa.text(f"DELETE FROM {TABLE}"))  # noqa: S608 - constant SQL
            _install(a)
            snapshot = str(a.execute(sa.text("SELECT pg_export_snapshot()")).scalar())
            if not _SNAPSHOT_ID.match(snapshot):
                raise RuntimeError(f"Unexpected snapshot id: {snapshot!r}")
            tx_b = b.begin()
            b.execute(sa.text(f"SET TRANSACTION SNAPSHOT '{snapshot}'"))
        except BaseException:
            tx_a.rollback()
            raise
        tx_a.commit()
        try:
            b.execute(sa.text(f"SET LOCAL statement_timeout = '{AGGREGATE_TIMEOUT}'"))
            for query in _AGGREGATE_SQL:
                result = b.execute(sa.text(query), {"metric_first": METRIC_FIRST_SEEN, "metric_open": METRIC_OPEN_SEEN})
                for org, metric, day, kind, provider, iid, findings, closed, last_seen_at in result:
                    rows.append(
                        {
                            "org": org,
                            "metric": metric,
                            "day": day,
                            "kind": kind,
                            "provider": provider,
                            "iid": iid,
                            "findings": int(findings),
                            "closed": int(closed),
                            "last_seen_at": last_seen_at,
                        }
                    )
        finally:
            tx_b.rollback()
    # Added in READ COMMITTED: an upsert in the snapshot session would fail on a row a trigger wrote since.
    with engine.begin() as c:
        for start in range(0, len(rows), _ADD_BATCH):
            c.execute(sa.text(_ADD_ROWS_SQL), rows[start : start + _ADD_BATCH])
    logger.info("Exposure finding counts rebuilt: %s rows", len(rows))
    return len(rows)


def drop(conn: sa.Connection) -> None:
    """The triggers and their functions dropped (the downgrade)."""
    for statement in DROP_SQL:
        conn.execute(sa.text(statement))
