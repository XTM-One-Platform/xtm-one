"""a sync may run once; every imported row belongs to a sync (#5308)

#5308: an inventory import is a sync with the schedule ``once``: queued at
save, run once, then listed with no next run, editable to a repeating
schedule like any other sync. The check constraint on ``frequency`` widens to
accept it. Every stored row already satisfies the new rule, so the constraint
is added NOT VALID then validated, which takes no lock that blocks readers.

The data step gives the rows an earlier one-off import wrote a sync of their
own: for each ``(section, source)`` of the primary organization whose rows
carry no ``sync_id`` and whose source is an integration an import can read
(``SECTION_SOURCES`` of ``services/inventory/platform_import.py`` as of this
revision), one inbound sync with the schedule Once is saved (no filter, no
removal of rows gone upstream, owned by the last importer when the profile
names one, else the first administrator) and the rows are stamped with its id.
The table then lists them as one sync each, editable and deletable like any
other. Rows a person typed or that an earlier release handed to people
(source ``manual``) are not touched. Rows are stamped ``_BATCH`` at a time in
an ``autocommit_block``, each batch committed on its own under the session
``lock_timeout``; a re-run finds no unstamped row and saves nothing.

The downgrade turns a one-off sync into a disabled daily one (it has no
repeating schedule to fall back on) and leaves the row stamps as they are.

Revision ID: v5308once01
Revises: s5261soft01
Create Date: 2026-12-13 14:10:00.000000
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from app.core.migration_ddl import (DEFAULT_LOCK_TIMEOUT, set_lock_timeout,
                                    terminate_lock_holders)

revision: str = "v5308once01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s5261soft01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "organization_context_syncs"
_NAME = "ck_organization_context_syncs_frequency_valid"
_BATCH = 5000

#: The integrations an import reads, per section, frozen at this revision (``platform_import.SECTION_SOURCES``).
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
#: section -> (the table of its rows, the integrations an import of it reads).
_SECTION_TABLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "assets": ("organization_asset_records", _ASSET_SOURCES),
    "asset_groups": ("organization_asset_groups", _GROUP_SOURCES),
}
#: The primary assets live in the profile itself; only OpenCRQ imports them.
_PRIMARY_ASSET_SOURCES: tuple[str, ...] = ("opencrq",)


def _swap(rule: str) -> None:
    conn = op.get_bind()
    terminate_lock_holders(conn, _TABLE)
    set_lock_timeout(conn)
    conn.execute(sa.text(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS {_NAME}"))
    conn.execute(sa.text(f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_NAME} CHECK ({rule}) NOT VALID"))
    conn.execute(sa.text(f"ALTER TABLE {_TABLE} VALIDATE CONSTRAINT {_NAME}"))


def _primary_organization(conn: sa.engine.Connection) -> uuid.UUID | None:
    return conn.execute(
        sa.text("SELECT id FROM organizations WHERE role = 'primary' ORDER BY created_at LIMIT 1")
    ).scalar()


def _owner(conn: sa.engine.Connection, organization_id: uuid.UUID) -> uuid.UUID | None:
    """The last importer the profile names, else the first active administrator."""
    importer = conn.execute(
        sa.text(
            "SELECT p.author_user_id FROM organization_profiles p JOIN users u ON u.id = p.author_user_id "
            "WHERE p.organization_id = CAST(:org AS uuid) AND p.source = 'import' LIMIT 1"
        ),
        {"org": str(organization_id)},
    ).scalar()
    if isinstance(importer, uuid.UUID):
        return importer
    admin = conn.execute(
        sa.text("SELECT id FROM users WHERE role = 'admin' AND is_active ORDER BY created_at LIMIT 1")
    ).scalar()
    return admin if isinstance(admin, uuid.UUID) else None


def _save_once_sync(
    conn: sa.engine.Connection, *, section: str, source: str, owner: uuid.UUID | None, last_run: object
) -> str:
    sync_id = uuid.uuid4()
    conn.execute(
        sa.text(
            f"INSERT INTO {_TABLE} (id, section, source, filters, batch_type, remove_gone, direction, "  # noqa: S608
            "frequency, enabled, owner_user_id, next_run_at, last_run_at) VALUES (CAST(:id AS uuid), "
            "CAST(:section AS varchar), CAST(:source AS varchar), CAST('{}' AS jsonb), '', false, 'inbound', "
            "'once', true, CAST(:owner AS uuid), NULL, CAST(:last_run AS timestamptz))"
        ),
        {
            "id": str(sync_id),
            "section": section,
            "source": source,
            "owner": str(owner) if owner is not None else None,
            "last_run": last_run,
        },
    )
    return str(sync_id)


def stamp_unsynced_rows(conn: sa.engine.Connection, batch_size: int = _BATCH) -> dict[str, int]:
    """Give the rows of each one-off import a sync with the schedule Once; ``section:source`` -> rows stamped.

    Meant for an autocommit connection: every statement is its own transaction, so ``lock_timeout``
    is set for the session and put back afterwards.
    """
    organization_id = _primary_organization(conn)
    if organization_id is None:
        return {}
    org = str(organization_id)
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    stamped: dict[str, int] = {}
    try:
        owner = _owner(conn, organization_id)
        for section, (table, sources) in _SECTION_TABLES.items():
            found = conn.execute(
                sa.text(
                    f"SELECT lower(source) AS source, max(updated_at) AS last_run FROM {table} "  # noqa: S608
                    "WHERE organization_id = CAST(:org AS uuid) AND sync_id = '' "
                    "AND lower(source) = ANY(CAST(:sources AS text[])) GROUP BY lower(source) ORDER BY 1"
                ),
                {"org": org, "sources": list(sources)},
            ).all()
            for source, last_run in found:
                sync_id = _save_once_sync(conn, section=section, source=source, owner=owner, last_run=last_run)
                total = 0
                while True:
                    count = conn.execute(
                        sa.text(
                            f"UPDATE {table} SET sync_id = CAST(:sync AS varchar) WHERE id IN ("  # noqa: S608
                            f"SELECT id FROM {table} WHERE organization_id = CAST(:org AS uuid) AND sync_id = '' "
                            "AND lower(source) = CAST(:source AS text) LIMIT CAST(:batch AS integer))"
                        ),
                        {"sync": sync_id, "org": org, "source": source, "batch": batch_size},
                    ).rowcount
                    if not count:
                        break
                    total += count
                stamped[f"{section}:{source}"] = total
        stamped.update(_stamp_primary_assets(conn, org, owner))
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
    return stamped


def _stamp_primary_assets(conn: sa.engine.Connection, org: str, owner: uuid.UUID | None) -> dict[str, int]:
    """The primary assets are a list of the profile (200 at most): one statement per source."""
    stamped: dict[str, int] = {}
    for source in _PRIMARY_ASSET_SOURCES:
        count, last_run = conn.execute(
            sa.text(
                "SELECT count(*), max(p.updated_at) FROM organization_profiles p, "
                "jsonb_array_elements(CASE WHEN jsonb_typeof(p.profile -> 'primary_assets') = 'array' "
                "THEN p.profile -> 'primary_assets' ELSE '[]'::jsonb END) e "
                "WHERE p.organization_id = CAST(:org AS uuid) AND coalesce(e ->> 'sync_id', '') = '' "
                "AND lower(coalesce(e ->> 'source', '')) = CAST(:source AS text)"
            ),
            {"org": org, "source": source},
        ).one()
        if not count:
            continue
        sync_id = _save_once_sync(conn, section="primary_assets", source=source, owner=owner, last_run=last_run)
        conn.execute(
            sa.text(
                "UPDATE organization_profiles SET profile = jsonb_set(profile, '{primary_assets}', ("
                "SELECT jsonb_agg(CASE WHEN coalesce(e ->> 'sync_id', '') = '' "
                "AND lower(coalesce(e ->> 'source', '')) = CAST(:source AS text) "
                "THEN e || jsonb_build_object('sync_id', CAST(:sync AS text)) ELSE e END ORDER BY n) "
                "FROM jsonb_array_elements(profile -> 'primary_assets') WITH ORDINALITY t(e, n))) "
                "WHERE organization_id = CAST(:org AS uuid) AND jsonb_typeof(profile -> 'primary_assets') = 'array'"
            ),
            {"org": org, "source": source, "sync": sync_id},
        )
        stamped[f"primary_assets:{source}"] = int(count)
    return stamped


def upgrade() -> None:
    _swap("frequency IN ('once', 'hourly', 'daily', 'weekly')")
    # Commits the constraint first: the stamping never runs under the syncs table's lock.
    with op.get_context().autocommit_block():
        stamp_unsynced_rows(op.get_bind())


def downgrade() -> None:
    # A one-off sync has no repeating schedule to fall back on: it becomes a disabled daily sync.
    op.get_bind().execute(
        sa.text(
            "UPDATE organization_context_syncs SET frequency = 'daily', enabled = false, next_run_at = NULL "
            "WHERE frequency = 'once'"
        )
    )
    _swap("frequency IN ('hourly', 'daily', 'weekly')")
