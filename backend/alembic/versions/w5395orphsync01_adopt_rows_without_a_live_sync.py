"""Platform rows with no live sync get a Once sync (#5395)

#5395: rows a platform wrote into the inventory records (assets, asset groups) whose
``sync_id`` is empty or names a sync that no longer exists were a dead end in
CTEM > Inventory > Sources: a source with one action, Delete, nothing editable. From
#5395 a deleted sync that keeps its rows stays listed as Once, so no new orphan is
made; this migration adopts the existing ones.

For each (section, source) of such rows of the primary organization, with the source
a platform that can feed that section (``platform_import.SECTION_SOURCES``):
- a live inbound sync of that section and source exists: the rows are stamped with it;
- else a Once sync is created (inbound, no filter, no next run, disabled until an
  administrator saves it, which sets its owner) and the rows are stamped with it.

Data only, batched per (section, source): no DDL, no lock beyond the rows updated
(backend/AGENTS.md rules 2 and 4). Idempotent: a second run finds no orphan row.
Downgrade deletes the syncs this migration created (``last_result.adopted_by``) and
clears the stamp it wrote on their rows; the rows stay.

Revision ID: w5395orphsync01
Revises: p5263pasrc01
Create Date: 2026-12-14 08:40:00.000000
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "w5395orphsync01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "p5263pasrc01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

MARK = "w5395orphsync01"
#: The inventory section of a sync -> the records table its rows live in.
TABLES: dict[str, str] = {"assets": "organization_asset_records", "asset_groups": "organization_asset_groups"}
#: Sources whose rows a person or a file wrote: never a platform, never adopted.
HAND_SOURCES = ("manual", "csv", "api")


def _section_sources() -> dict[str, tuple[str, ...]]:
    from app.services.inventory.platform_import import SECTION_SOURCES

    return {section: tuple(SECTION_SOURCES.get(section, ())) for section in TABLES}


def _orphans(conn: sa.engine.Connection, table: str, section: str, organization_id: object) -> list[str]:
    """The lower-cased platform sources of *table* with rows no live sync of *section* stamped."""
    rows = conn.execute(
        sa.text(
            f"""
            SELECT DISTINCT lower(r.source) AS source
              FROM {table} r
             WHERE r.organization_id = CAST(:org AS uuid)
               AND r.external_id <> ''
               AND lower(r.source) <> ALL(CAST(:hand AS text[]))
               AND lower(r.source) NOT LIKE 'agent:%'
               AND NOT EXISTS (
                   SELECT 1 FROM organization_context_syncs s
                    WHERE s.id::text = r.sync_id AND s.section = :section
               )
            """  # noqa: S608 - no input: the table name is a module constant
        ),
        {"org": str(organization_id), "hand": list(HAND_SOURCES), "section": section},
    )
    return [str(r.source) for r in rows]


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table("organization_context_syncs") or not inspector.has_table("organizations"):
        return
    primary = conn.execute(sa.text("SELECT id FROM organizations WHERE role = 'primary'")).scalar()
    if primary is None:
        return
    allowed = _section_sources()
    adopted = created = 0
    for section, table in TABLES.items():
        if not inspector.has_table(table):
            continue
        for source in _orphans(conn, table, section, primary):
            if source not in allowed[section]:
                logger.info("#5395: %s rows of %s left as they are (no sync can read them)", section, source)
                continue
            sync_id = conn.execute(
                sa.text(
                    """
                    SELECT id FROM organization_context_syncs
                     WHERE section = :section AND lower(source) = :source AND direction = 'inbound'
                     ORDER BY created_at LIMIT 1
                    """
                ),
                {"section": section, "source": source},
            ).scalar()
            if sync_id is None:
                sync_id = uuid.uuid4()
                conn.execute(
                    sa.text(
                        """
                        INSERT INTO organization_context_syncs
                            (id, section, source, filters, batch_type, remove_gone, excluded_external_ids,
                             direction, outbound_ids, frequency, hour, minute, weekday, timezone, enabled,
                             paused_reason, owner_user_id, next_run_at, last_run_at, last_result, created_at)
                        VALUES
                            (CAST(:id AS uuid), :section, :source, '{}'::jsonb, '', true, '[]'::jsonb,
                             'inbound', '{}'::jsonb, 'once', 6, 0, 0, 'UTC', false,
                             '', NULL, NULL, NULL, CAST(:result AS jsonb), now())
                        """
                    ),
                    {
                        "id": str(sync_id),
                        "section": section,
                        "source": source,
                        "result": json.dumps({"adopted_by": MARK}),
                    },
                )
                created += 1
            count = conn.execute(
                sa.text(
                    f"""
                    UPDATE {table} r SET sync_id = :sync
                     WHERE r.organization_id = CAST(:org AS uuid)
                       AND lower(r.source) = :source
                       AND r.external_id <> ''
                       AND NOT EXISTS (
                           SELECT 1 FROM organization_context_syncs s
                            WHERE s.id::text = r.sync_id AND s.section = :section
                       )
                    """  # noqa: S608 - no input: the table name is a module constant
                ),
                {"sync": str(sync_id), "org": str(primary), "source": source, "section": section},
            ).rowcount
            adopted += count or 0
    logger.info("#5395: %d row(s) adopted, %d Once sync(s) created", adopted, created)


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table("organization_context_syncs"):
        return
    ids = [
        str(r.id)
        for r in conn.execute(
            sa.text("SELECT id FROM organization_context_syncs WHERE last_result ->> 'adopted_by' = :mark"),
            {"mark": MARK},
        )
    ]
    if not ids:
        return
    for table in TABLES.values():
        if inspector.has_table(table):
            conn.execute(
                sa.text(f"UPDATE {table} SET sync_id = '' WHERE sync_id = ANY(CAST(:ids AS text[]))"),  # noqa: S608
                {"ids": ids},
            )
    conn.execute(sa.text("DELETE FROM organization_context_syncs WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})
