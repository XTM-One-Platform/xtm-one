"""exposure findings: re-key the rows keyed on their own asset

#5242: an OpenAEV finding (a port, a service, a host it found) carries no CVE, no
check and no rule, so its finding key fell back to the signal's subject, the
asset it is on: ``finding_key == asset_key``. Every exposure of one host then
folded into ONE row, each delivery overwriting the last. From this release the
key is the source's own finding id (``id:<external_id>``).

This migration gives each row keyed on its own asset that key, from the
``external_id`` the row kept (the last finding delivered: the earlier ones were
overwritten and come back as their own rows at their next delivery or sync). A
row with no external id, or whose new key another row of the same source and
asset already holds, is left as it is. State, sightings, use and asset links are
kept: only ``finding_key`` changes. The count re-keyed is logged.

#5245: it also adds ``main_value``, what the finding is with its asset aside, the
value the Finding column of every findings table shows, sorts and searches on.
The rows already stored get it from their key and title here (the asset's own
name cut off the title's end); each delivery then writes it from
``services/exposure_findings.main_value``.

Lock profile: one nullable column without a default is a catalog change (no
table rewrite), added under ``terminate_lock_holders`` and ``set_lock_timeout``
(rule 5), skipped when it exists. The re-key and the backfill then run in an
``autocommit_block`` (rule 4: no unbounded ``UPDATE`` in the migration
transaction): the block first commits the ``ADD COLUMN``, which releases its
lock, then every batch is one ``UPDATE`` of at most ``BATCH`` rows committed on
its own, under the session ``lock_timeout``. An interrupted run resumes where it
stopped: a re-keyed row no longer matches the re-key, a filled row no longer
matches the backfill (``main_value IS NULL``).

Downgrade drops ``main_value``; the re-key is kept: the old key carried nothing
the new one does not.

Revision ID: f5242fkey01
Revises: p5187orgprof01
Create Date: 2026-12-13 00:10:00.000000
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (DEFAULT_LOCK_TIMEOUT, column_exists,
                                    set_lock_timeout, terminate_lock_holders)

revision: str = "f5242fkey01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "p5187orgprof01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: Written out: a migration never imports a constant later releases may change.
SOURCE_ID_PREFIX = "id:"
#: The longest finding key the column holds.
KEY_MAX = 300
#: Rows one batch of the re-key or the backfill updates, each batch committed on its own (rule 4).
BATCH = 5000

#: One batch of the re-key. A row whose new key would equal its asset key is never selected, so the loop ends.
REKEY = sa.text(
    """
    UPDATE exposure_findings AS f
       SET finding_key = LEFT(CAST(:prefix AS text) || f.external_id, CAST(:key_max AS integer))
     WHERE f.id IN (
        SELECT c.id FROM exposure_findings AS c
         WHERE lower(c.finding_key) = lower(c.asset_key)
           AND c.external_id IS NOT NULL
           AND c.external_id <> ''
           AND lower(LEFT(CAST(:prefix AS text) || c.external_id, CAST(:key_max AS integer))) <> lower(c.asset_key)
           AND NOT EXISTS (
               SELECT 1 FROM exposure_findings AS o
                WHERE o.organization_id = c.organization_id
                  AND o.source_provider = c.source_provider
                  AND o.integration_id = c.integration_id
                  AND o.asset_key = c.asset_key
                  AND o.finding_key = LEFT(CAST(:prefix AS text) || c.external_id, CAST(:key_max AS integer))
           )
         LIMIT :batch
     )
    """
)


#: The longest main value the column holds.
VALUE_MAX = 300

#: #5245: the stored rows' main value, as ``exposure_findings.main_value`` builds it from the row alone: a CVE
#: and its installed version; else the title without its trailing ``on <asset>`` and its leading type word
#: (a secret keeps a short fingerprint after it); else the check, rule or key the row names, never the asset.
#: One batch: only rows still unfilled, and the value is never NULL, so a filled row leaves the loop.
BACKFILL = sa.text(
    r"""
    WITH bare AS (
        SELECT id,
               btrim(regexp_replace(
                   CASE WHEN length(coalesce(title, '')) > length(asset_key) + 4
                         AND lower(right(title, length(asset_key) + 4)) = lower(' on ' || asset_key)
                        THEN left(title, length(title) - length(asset_key) - 4)
                        ELSE coalesce(title, '') END,
                   '^(PORTSCAN|PORT|IPV4|IPV6|COMPUTER|ASSET|TEXT|VULNERABILITY|WEAKNESS)\s+', ''
               )) AS value
          FROM exposure_findings
         WHERE main_value IS NULL
         LIMIT :batch
    )
    UPDATE exposure_findings AS f
       SET main_value = coalesce(LEFT(CASE
           WHEN f.finding_key ~* '^CVE-[0-9]{4}-[0-9]{4,}$'
               THEN btrim(f.finding_key || ' ' || coalesce(f.installed_version, ''))
           WHEN f.kind = 'secret' AND b.value <> '' AND coalesce(f.secret_fingerprint, '') <> ''
               THEN b.value || ' (' || left(f.secret_fingerprint, 8) || ')'
           WHEN f.kind = 'secret' AND b.value = ''
               THEN left(coalesce(f.secret_fingerprint, ''), 8)
           WHEN b.value <> '' THEN b.value
           WHEN f.finding_key LIKE 'check:%' OR f.finding_key LIKE 'code:%'
               THEN substr(f.finding_key, 6 + (f.finding_key LIKE 'check:%')::int)
           WHEN f.finding_key LIKE 'id:%' OR lower(f.finding_key) = lower(f.asset_key) THEN f.finding_key
           ELSE f.finding_key END, :value_max), '')
      FROM bare AS b
     WHERE b.id = f.id
    """
)


def run_in_batches(conn: sa.engine.Connection, statement: sa.TextClause, params: dict[str, object]) -> int:
    """Run one batch *statement* until it updates no row; how many rows it updated in all.

    Meant for an autocommit connection, where every statement is its own transaction:
    ``lock_timeout`` is set for the session and put back afterwards (``SET LOCAL`` would not
    outlive the statement).
    """
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    total = 0
    try:
        while True:
            updated = conn.execute(statement, {**params, "batch": BATCH}).rowcount
            if not updated:
                return total
            total += updated
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})


def upgrade() -> None:
    conn = op.get_bind()
    if not column_exists(conn, "exposure_findings", "main_value"):
        terminate_lock_holders(conn, "exposure_findings")
        set_lock_timeout(conn)
        op.execute(sa.text(f"ALTER TABLE exposure_findings ADD COLUMN IF NOT EXISTS main_value VARCHAR({VALUE_MAX})"))
    # Commits the ADD COLUMN first: the batches never run under its lock.
    with op.get_context().autocommit_block():
        batch_conn = op.get_bind()
        rekeyed = run_in_batches(batch_conn, REKEY, {"prefix": SOURCE_ID_PREFIX, "key_max": KEY_MAX})
        logger.info("#5242: %s exposure finding(s) keyed on their asset re-keyed on their source id", rekeyed)
        filled = run_in_batches(batch_conn, BACKFILL, {"value_max": VALUE_MAX})
        logger.info("#5245: main_value filled on %s exposure finding(s)", filled)


def downgrade() -> None:
    """Drop ``main_value``; the re-key stays: the asset key the rows held named nothing the source id does not."""
    conn = op.get_bind()
    if column_exists(conn, "exposure_findings", "main_value"):
        terminate_lock_holders(conn, "exposure_findings")
        set_lock_timeout(conn)
        op.execute(sa.text("ALTER TABLE exposure_findings DROP COLUMN IF EXISTS main_value"))
