"""exposure findings: key cloud findings on their policy, severities on one scale

#5228: a Prisma Cloud alert carries its policy under ``policy_id``, which the finding key did not read, so the
key fell back to the resource name (the signal's ref): two policies violated on one resource folded into one row.
From this release the key is ``check:<policy id>@<resource>``: the asset is the ``path|account`` group, so the
resource stays in the key and one policy on two resources of one account stays two rows. This migration re-keys
the stored Prisma Cloud rows from the ``policy_id`` their signal kept (``ctem_signals.evidence``, matched on the
source's alert id) and the resource their old key holds. One row per new key and asset is re-keyed: a row whose
new key another row of the same source and asset already holds, or another row of the same batch takes, is left
as it is. Only ``finding_key`` changes.

#5231: a reader stored the source's own severity (Qualys ``4``, a CVSS number, ``moderate``); the filter and the
sort read words. From this release every finding is written on ``critical``, ``high``, ``medium``, ``low``,
``info`` (``services/exposure_findings.normalize_severity``). This migration rewrites the stored values the same
way; a value that names no level is cleared.

Lock profile: no DDL. Both rewrites run in an ``autocommit_block`` (rule 4: no unbounded ``UPDATE`` in the
migration transaction), each batch one ``UPDATE`` of at most ``BATCH`` rows committed on its own under the session
``lock_timeout``. An interrupted run resumes where it stopped: a re-keyed row no longer matches the re-key, a
rewritten severity is on the scale and no longer selected.

Downgrade changes nothing: the old keys and raw severities named nothing the new ones do not.

Revision ID: f5228sev01
Revises: f5242fkey01
Create Date: 2026-12-13 09:40:00.000000
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT

revision: str = "f5228sev01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "f5242fkey01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: Written out: a migration never imports a constant later releases may change.
PROVIDER = "prisma_cloud"
CHECK_PREFIX = "check:"
#: The longest finding key the column holds.
KEY_MAX = 300
#: Rows one batch updates, each batch committed on its own (rule 4).
BATCH = 5000

#: One batch of the #5228 re-key: a Prisma Cloud row whose signal names a policy and whose key is the resource.
#: ``DISTINCT ON`` the unique constraint's columns: two rows of one batch never take the same key.
REKEY = sa.text(
    """
    WITH policy AS (
        SELECT DISTINCT ON (f.id) f.id, f.organization_id, f.source_provider, f.integration_id, f.asset_key,
               LEFT(CAST(:prefix AS text) || LEFT(btrim(s.evidence::jsonb ->> 'policy_id'), 200) || '@' || f.finding_key,
                    CAST(:key_max AS integer)) AS new_key
          FROM exposure_findings AS f
          JOIN ctem_signals AS s
            ON s.organization_id = f.organization_id
           AND s.source_provider = f.source_provider
           AND s.source_external_id = f.external_id
         WHERE f.source_provider = :provider
           AND f.finding_key NOT LIKE 'CVE-%'
           AND f.finding_key NOT LIKE CAST(:prefix AS text) || '%'
           AND f.finding_key NOT LIKE 'id:%'
           AND coalesce(btrim(s.evidence::jsonb ->> 'policy_id'), '') <> ''
         ORDER BY f.id
    ),
    todo AS (
        SELECT DISTINCT ON (p.organization_id, p.source_provider, p.integration_id, p.asset_key, p.new_key)
               p.id, p.new_key
          FROM policy AS p
         WHERE NOT EXISTS (
               SELECT 1 FROM exposure_findings AS o
                WHERE o.organization_id = p.organization_id
                  AND o.source_provider = p.source_provider
                  AND o.integration_id = p.integration_id
                  AND o.asset_key = p.asset_key
                  AND o.finding_key = p.new_key
         )
         ORDER BY p.organization_id, p.source_provider, p.integration_id, p.asset_key, p.new_key, p.id
         LIMIT :batch
    )
    UPDATE exposure_findings AS f SET finding_key = t.new_key FROM todo AS t WHERE f.id = t.id
    """
)

#: One batch of the #5231 rewrite, the mapping of ``exposure_findings.normalize_severity`` written out.
SEVERITY = sa.text(
    r"""
    WITH todo AS (
        SELECT id, lower(btrim(severity)) AS raw FROM exposure_findings
         WHERE severity IS NOT NULL
           AND severity NOT IN ('critical', 'high', 'medium', 'low', 'info')
         LIMIT :batch
    )
    UPDATE exposure_findings AS f
       SET severity = CASE
           WHEN split_part(t.raw, ' ', 1) IN ('critical', 'urgent') THEN 'critical'
           WHEN split_part(t.raw, ' ', 1) IN ('high', 'important', 'serious') THEN 'high'
           WHEN split_part(t.raw, ' ', 1) IN ('medium', 'moderate') THEN 'medium'
           WHEN split_part(t.raw, ' ', 1) IN ('low', 'minimal') THEN 'low'
           WHEN split_part(t.raw, ' ', 1) IN ('info', 'informational', 'information', 'none', 'negligible')
               THEN 'info'
           WHEN t.raw ~ '^[0-5]$' THEN (ARRAY['info', 'info', 'low', 'medium', 'high', 'critical'])[t.raw::int + 1]
           WHEN t.raw ~ '^[0-9]+(\.[0-9]+)?$' AND t.raw::numeric <= 10 THEN CASE
               WHEN t.raw::numeric >= 9 THEN 'critical'
               WHEN t.raw::numeric >= 7 THEN 'high'
               WHEN t.raw::numeric >= 4 THEN 'medium'
               WHEN t.raw::numeric > 0 THEN 'low'
               ELSE 'info' END
           ELSE NULL END
      FROM todo AS t
     WHERE f.id = t.id
    """
)


def run_in_batches(conn: sa.engine.Connection, statement: sa.TextClause, params: dict[str, object]) -> int:
    """Run one batch *statement* until it updates no row; how many rows it updated in all."""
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
    with op.get_context().autocommit_block():
        conn = op.get_bind()
        rekeyed = run_in_batches(conn, REKEY, {"prefix": CHECK_PREFIX, "key_max": KEY_MAX, "provider": PROVIDER})
        logger.info("#5228: %s Prisma Cloud exposure finding(s) re-keyed on their policy", rekeyed)
        rewritten = run_in_batches(conn, SEVERITY, {})
        logger.info("#5231: %s exposure finding severity value(s) put on one scale", rewritten)


def downgrade() -> None:
    """Nothing to undo: the policy key and the scale carry everything the old values did."""
