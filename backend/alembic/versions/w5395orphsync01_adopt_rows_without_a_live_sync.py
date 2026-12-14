"""Platform rows with no live sync get a Once sync (#5395)

#5395: rows a platform wrote into the inventory records (assets, asset groups) whose
``sync_id`` is empty or names a sync that no longer exists were a dead end in
CTEM > Inventory > Sources: a source with one action, Delete, nothing editable. From
#5395 a deleted sync that keeps its rows stays listed as Once, so no new orphan is
made; this migration adopts the existing ones.

For each (section, source) of such rows of the primary organization, with the source
a platform that can feed that section (``platform_import.SECTION_SOURCES`` as of this
revision, frozen below):
- a live inbound sync of that section and source exists that never removes rows gone
  upstream (``remove_gone = false``): the rows are stamped with it;
- else a Once sync is created (inbound, no filter, ``remove_gone = false``, no next run,
  disabled until an administrator saves it, which sets its owner) and the rows are
  stamped with it. A live sync with ``remove_gone = true`` never adopts them: its next
  run would delete every adopted row outside its own read (rows with an empty stamp
  were kept as ``gone_kept`` until now), so removal stays an administrator's choice.

Data only (backend/AGENTS.md rules 2 and 4): the rows are stamped ``_BATCH`` at a time in
an ``autocommit_block``, each batch committed on its own under the session
``lock_timeout`` (the ``v5308once01`` convention). Idempotent: a re-run finds no orphan
row, and a run cut half way reuses the Once sync it created for that source.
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
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT

revision: str = "w5395orphsync01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "p5263pasrc01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

MARK = "w5395orphsync01"
_BATCH = 5000

#: The platforms an import reads, per section, frozen at this revision (``platform_import.SECTION_SOURCES``).
_ASSET_SOURCES: tuple[str, ...] = (
    "openaev",
    "opencti",
    "opencrq",
    "intune",
    "defender",
    "tanium",
    "crowdstrike",
    "servicenow",
    "github",
    "gitlab",
    "wiz",
    "aws",
    "azure",
    "runzero",
    "gcp",
    "tenable",
    "qualys",
    "rapid7",
    "kubernetes",
    "entra",
    "okta",
    "prisma_cloud",
    "sentinelone",
    "snyk",
)
_GROUP_SOURCES: tuple[str, ...] = (
    "openaev",
    "intune",
    "tanium",
    "crowdstrike",
    "servicenow",
    "wiz",
    "aws",
    "azure",
    "gcp",
    "tenable",
    "qualys",
    "rapid7",
    "kubernetes",
    "sentinelone",
    "prisma_cloud",
    "runzero",
)
#: section -> (the records table its rows live in, the platforms that can feed it).
_SECTION_TABLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "assets": ("organization_asset_records", _ASSET_SOURCES),
    "asset_groups": ("organization_asset_groups", _GROUP_SOURCES),
}
#: A row no live sync of its section stamped (empty stamp, or a sync that no longer exists).
_ORPHAN = (
    "r.organization_id = CAST(:org AS uuid) AND r.external_id <> '' AND NOT EXISTS ("
    "SELECT 1 FROM organization_context_syncs s WHERE s.id::text = r.sync_id AND s.section = :section)"
)


def _orphans(conn: sa.engine.Connection, table: str, section: str, org: str, sources: tuple[str, ...]) -> list[str]:
    """The lower-cased platform sources of *table* with rows no live sync of *section* stamped."""
    rows = conn.execute(
        sa.text(
            f"SELECT DISTINCT lower(r.source) AS source FROM {table} r WHERE {_ORPHAN} "  # noqa: S608 - module constants
            "AND lower(r.source) = ANY(CAST(:sources AS text[])) ORDER BY 1"
        ),
        {"org": org, "section": section, "sources": list(sources)},
    )
    return [str(r.source) for r in rows]


def _target_sync(conn: sa.engine.Connection, section: str, source: str) -> str | None:
    """A live inbound sync of *section* and *source* that never removes rows: the Once sync this migration
    created first (a re-run after a cut), else the oldest one."""
    found = conn.execute(
        sa.text(
            "SELECT id FROM organization_context_syncs WHERE section = :section AND lower(source) = :source "
            "AND direction = 'inbound' AND NOT remove_gone "
            "ORDER BY coalesce(last_result ->> 'adopted_by', '') = :mark DESC, created_at LIMIT 1"
        ),
        {"section": section, "source": source, "mark": MARK},
    ).scalar()
    return str(found) if found is not None else None


def _save_once_sync(conn: sa.engine.Connection, section: str, source: str) -> str:
    sync_id = str(uuid.uuid4())
    conn.execute(
        sa.text(
            """
            INSERT INTO organization_context_syncs
                (id, section, source, filters, batch_type, remove_gone, excluded_external_ids,
                 direction, outbound_ids, frequency, hour, minute, weekday, timezone, enabled,
                 paused_reason, owner_user_id, next_run_at, last_run_at, last_result, created_at)
            VALUES
                (CAST(:id AS uuid), :section, :source, '{}'::jsonb, '', false, '[]'::jsonb,
                 'inbound', '{}'::jsonb, 'once', 6, 0, 0, 'UTC', false,
                 '', NULL, NULL, NULL, CAST(:result AS jsonb), now())
            """
        ),
        {"id": sync_id, "section": section, "source": source, "result": json.dumps({"adopted_by": MARK})},
    )
    return sync_id


def adopt_orphan_rows(conn: sa.engine.Connection, batch_size: int = _BATCH) -> dict[str, int]:
    """Stamp the rows no live sync holds; ``section:source`` -> rows stamped.

    Meant for an autocommit connection: every statement is its own transaction, so ``lock_timeout``
    is set for the session and put back afterwards.
    """
    inspector = sa.inspect(conn)
    if not inspector.has_table("organization_context_syncs") or not inspector.has_table("organizations"):
        return {}
    primary = conn.execute(
        sa.text("SELECT id FROM organizations WHERE role = 'primary' ORDER BY created_at LIMIT 1")
    ).scalar()
    if primary is None:
        return {}
    org = str(primary)
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    stamped: dict[str, int] = {}
    try:
        for section, (table, sources) in _SECTION_TABLES.items():
            if not inspector.has_table(table):
                continue
            for source in _orphans(conn, table, section, org, sources):
                sync_id = _target_sync(conn, section, source) or _save_once_sync(conn, section, source)
                total = 0
                while True:
                    count = conn.execute(
                        sa.text(
                            f"UPDATE {table} SET sync_id = CAST(:sync AS varchar) WHERE id IN ("  # noqa: S608
                            f"SELECT r.id FROM {table} r WHERE {_ORPHAN} "
                            "AND lower(r.source) = CAST(:source AS text) LIMIT CAST(:batch AS integer))"
                        ),
                        {"sync": sync_id, "org": org, "section": section, "source": source, "batch": batch_size},
                    ).rowcount
                    if not count:
                        break
                    total += count
                stamped[f"{section}:{source}"] = total
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
    return stamped


def upgrade() -> None:
    # Each batch commits on its own: no transaction holds the row locks of a whole source at boot.
    with op.get_context().autocommit_block():
        stamped = adopt_orphan_rows(op.get_bind(), batch_size=_BATCH)
    logger.info("#5395: %d row(s) adopted over %d source(s)", sum(stamped.values()), len(stamped))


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
    for table, _sources in _SECTION_TABLES.values():
        if inspector.has_table(table):
            conn.execute(
                sa.text(f"UPDATE {table} SET sync_id = '' WHERE sync_id = ANY(CAST(:ids AS text[]))"),  # noqa: S608
                {"ids": ids},
            )
    conn.execute(sa.text("DELETE FROM organization_context_syncs WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})
