"""signals, exposure policy and cases settings out of the organization profile (#5251)

Adds ``signals_settings``, ``exposure_policy_settings`` and ``cases_settings``
(``models/domain_settings.py``): one row per organization each, with a
``revision`` lock. Each organization's profile row (``organization_profiles``)
gives each table the fields of its domain, copied as they are stored (no
validation, nothing dropped): the copy is lossless and a row already there is
kept, so a re-run copies nothing twice.

The copy is bounded: one statement per organization and table, each committed on
its own (rule 4). Lock profile: every lock-taking DDL runs under
``terminate_lock_holders`` and ``set_lock_timeout`` (rule 5).

Once copied, the keys leave the profile JSON (only where the settings row
exists), so each setting has one home.

The asset and group lists (``assets_exposure``, ``asset_groups``) leave the
profile JSON of every organization whose asset records are imported
(``organization_asset_imports``, #1543): the records are their only home and
the JSON copy was stale since the import. Before the import the lists stay (the
import reads them). Downgrade leaves them out: the former code reads the
records once imported and never the JSON copy.

The inventory lists the profile JSON held (``primary_assets``, ``software``,
``shipped_products``) move to ``inventory_entries`` (``models/inventory_entries.py``,
#5251 S4b): one row per entry, in the list's order, its row copied as stored.
An organization whose entries of a kind exist keeps them (a re-run copies
nothing twice). Once copied (or empty), the key leaves the profile JSON.

Downgrade writes each list of ``inventory_entries`` back into its
organization's profile JSON, in order, and each settings row back into its
organization's profile JSON (the settings win over a key the profile still
holds), then drops the four tables.

Revision ID: s5251domset01
Revises: u5271oneowner01
Create Date: 2026-12-13 01:55:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT, set_lock_timeout, terminate_lock_holders

revision: str = "s5251domset01"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "u5271oneowner01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROFILES = "organization_profiles"

#: The profile keys each settings table takes, by table (``services/domain_settings.py`` names the same).
DOMAIN_FIELDS: dict[str, tuple[str, ...]] = {
    "signals_settings": (
        "signal_sources",
        "attack_surface",
        "evidence_health",
        "owned_domains",
        "address_ranges",
        "asset_identity",
    ),
    "exposure_policy_settings": (
        "prioritization_policy",
        "validation_sample_groups",
        "validation_reachability_controls",
        "posture_target",
    ),
    "cases_settings": (
        "case_attention",
        "cases_recompute",
        "case_default_owner",
        "case_decision_fallback",
        "ticketing",
    ),
}

# The keys of one domain present in one organization's profile become its settings row. The author is kept
# only while that user exists: ``organization_profiles.author_user_id`` has no foreign key (``p5187orgprof01``),
# so a deleted author leaves an id the settings tables' key to ``users`` refuses (#6214).
_COPY = """
    INSERT INTO {table} (id, organization_id, revision, settings, author_user_id, created_at, updated_at)
    SELECT gen_random_uuid(), p.organization_id, 1,
           COALESCE((SELECT jsonb_object_agg(e.key, e.value) FROM jsonb_each(p.profile) e
                     WHERE e.key = ANY(:keys)), '{{}}'::jsonb),
           u.id, p.created_at, p.updated_at
    FROM organization_profiles p
    LEFT JOIN users u ON u.id = p.author_user_id
    WHERE p.organization_id = :org
    ON CONFLICT (organization_id) DO NOTHING
"""

# Then the keys leave the profile JSON, once that organization's settings row holds them (#5251 S2c).
_STRIP = """
    UPDATE organization_profiles p SET profile = p.profile - CAST(:keys AS text[])
    WHERE p.organization_id = :org AND jsonb_exists_any(p.profile, CAST(:keys AS text[]))
      AND EXISTS (SELECT 1 FROM {table} s WHERE s.organization_id = p.organization_id)
"""

# The asset and group lists leave the profile JSON once the asset records own them (#5251 S4a).
_STRIP_LISTS = """
    UPDATE organization_profiles p SET profile = p.profile - CAST(:keys AS text[])
    WHERE p.organization_id = :org AND jsonb_exists_any(p.profile, CAST(:keys AS text[]))
      AND EXISTS (SELECT 1 FROM organization_asset_imports i WHERE i.organization_id = p.organization_id)
"""

#: The profile lists the asset records own (``services/organization_context.RECORD_LIST_FIELDS``).
RECORD_LIST_FIELDS: tuple[str, ...] = ("assets_exposure", "asset_groups")

#: The profile list each inventory entry kind comes from, and the key its name is read from
#: (``services/inventory_entries.ENTRY_KINDS``).
ENTRY_KINDS: dict[str, tuple[str, str]] = {
    "primary_assets": ("primary_asset", "name"),
    "software": ("software", "product"),
    "shipped_products": ("shipped_product", "product"),
}

_ENTRIES = "inventory_entries"

# The rows of one profile list become entries of its kind, in order, unless that kind is already there.
_COPY_ENTRIES = """
    INSERT INTO inventory_entries (id, organization_id, kind, position, name, data, created_at, updated_at)
    SELECT gen_random_uuid(), p.organization_id, CAST(:kind AS text), e.ord,
           left(btrim(COALESCE(e.value ->> CAST(:name_key AS text), '')), 200), e.value, p.created_at, p.updated_at
    FROM organization_profiles p,
         jsonb_array_elements(CASE WHEN jsonb_typeof(p.profile -> CAST(:field AS text)) = 'array'
                                   THEN p.profile -> CAST(:field AS text) ELSE '[]'::jsonb END)
         WITH ORDINALITY AS e(value, ord)
    WHERE p.organization_id = :org AND jsonb_typeof(e.value) = 'object'
      AND NOT EXISTS (SELECT 1 FROM inventory_entries x
                      WHERE x.organization_id = p.organization_id AND x.kind = CAST(:kind AS text))
"""

# Then the list leaves the profile JSON: once its entries exist, or when it holds nothing.
_STRIP_ENTRIES = """
    UPDATE organization_profiles p SET profile = p.profile - CAST(:field AS text)
    WHERE p.organization_id = :org AND jsonb_typeof(p.profile -> CAST(:field AS text)) = 'array'
      AND (jsonb_array_length(p.profile -> CAST(:field AS text)) = 0
           OR EXISTS (SELECT 1 FROM inventory_entries x
                      WHERE x.organization_id = p.organization_id AND x.kind = CAST(:kind AS text)))
"""

# Downgrade: the entries of one kind written back as the profile list, in order.
_COPY_ENTRIES_BACK = """
    UPDATE organization_profiles p
    SET profile = p.profile || jsonb_build_object(CAST(:field AS text), (
        SELECT jsonb_agg(x.data ORDER BY x.position) FROM inventory_entries x
        WHERE x.organization_id = p.organization_id AND x.kind = CAST(:kind AS text)))
    WHERE p.organization_id = :org
      AND EXISTS (SELECT 1 FROM inventory_entries x
                  WHERE x.organization_id = p.organization_id AND x.kind = CAST(:kind AS text))
"""

# Downgrade: the settings row merged back over its organization's profile.
_COPY_BACK = """
    UPDATE organization_profiles p SET profile = p.profile || s.settings
    FROM {table} s
    WHERE s.organization_id = p.organization_id AND p.organization_id = :org
"""


def _has_table(conn: sa.engine.Connection, name: str) -> bool:
    return bool(
        conn.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :n"
            ),
            {"n": name},
        ).scalar()
    )


def _per_organization(conn: sa.engine.Connection, statement: str, table: str, **params: object) -> int:
    """Run *statement* once per organization holding a profile, each its own committed statement.

    Meant for an autocommit connection: ``lock_timeout`` is set for the session and put back afterwards.
    """
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    written = 0
    try:
        orgs = conn.execute(sa.text("SELECT organization_id FROM organization_profiles ORDER BY 1")).all()
        for (org,) in orgs:
            written += conn.execute(sa.text(statement.format(table=table)), {"org": org, **params}).rowcount or 0
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})
    return written


def copy_profile_settings(conn: sa.engine.Connection) -> dict[str, int]:
    """Each organization's profile fields of each domain into that domain's table; rows written per table."""
    if not _has_table(conn, _PROFILES):
        return {}
    return {
        table: _per_organization(conn, _COPY, table, keys=list(keys))
        for table, keys in DOMAIN_FIELDS.items()
        if _has_table(conn, table)
    }


def strip_profile_settings(conn: sa.engine.Connection) -> dict[str, int]:
    """The domain keys removed from each profile whose settings row exists; profiles written per table."""
    if not _has_table(conn, _PROFILES):
        return {}
    return {
        table: _per_organization(conn, _STRIP, table, keys=list(keys))
        for table, keys in DOMAIN_FIELDS.items()
        if _has_table(conn, table)
    }


def strip_record_lists(conn: sa.engine.Connection) -> int:
    """The asset and group lists removed from each profile whose asset records are imported; profiles written."""
    if not _has_table(conn, _PROFILES) or not _has_table(conn, "organization_asset_imports"):
        return 0
    return _per_organization(conn, _STRIP_LISTS, _PROFILES, keys=list(RECORD_LIST_FIELDS))


def copy_inventory_entries(conn: sa.engine.Connection) -> dict[str, int]:
    """Each profile's primary assets, software and shipped products into ``inventory_entries``; rows per list."""
    if not _has_table(conn, _PROFILES) or not _has_table(conn, _ENTRIES):
        return {}
    return {
        field: _per_organization(conn, _COPY_ENTRIES, _ENTRIES, field=field, kind=kind, name_key=name_key)
        for field, (kind, name_key) in ENTRY_KINDS.items()
    }


def strip_inventory_lists(conn: sa.engine.Connection) -> dict[str, int]:
    """The inventory lists removed from each profile once copied (or empty); profiles written per list."""
    if not _has_table(conn, _PROFILES) or not _has_table(conn, _ENTRIES):
        return {}
    return {
        field: _per_organization(conn, _STRIP_ENTRIES, _ENTRIES, field=field, kind=kind)
        for field, (kind, _name_key) in ENTRY_KINDS.items()
    }


def copy_inventory_entries_back(conn: sa.engine.Connection) -> dict[str, int]:
    """Each kind of ``inventory_entries`` written back as its profile list; profiles written per list."""
    if not _has_table(conn, _PROFILES) or not _has_table(conn, _ENTRIES):
        return {}
    return {
        field: _per_organization(conn, _COPY_ENTRIES_BACK, _ENTRIES, field=field, kind=kind)
        for field, (kind, _name_key) in ENTRY_KINDS.items()
    }


def copy_settings_back(conn: sa.engine.Connection) -> dict[str, int]:
    """Each settings row merged back into its organization's profile JSON; rows written per table."""
    if not _has_table(conn, _PROFILES):
        return {}
    return {table: _per_organization(conn, _COPY_BACK, table) for table in DOMAIN_FIELDS if _has_table(conn, table)}


def _create(table: str) -> None:
    op.create_table(
        table,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE", name=f"fk_{table}_organization_id"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("settings", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "author_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index(f"uq_{table}_organization_id", table, ["organization_id"], unique=True)


def _create_entries() -> None:
    op.create_table(
        _ENTRIES,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE", name=f"fk_{_ENTRIES}_organization_id"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(200), nullable=False, server_default=""),
        sa.Column("data", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index(f"uq_{_ENTRIES}_position", _ENTRIES, ["organization_id", "kind", "position"], unique=True)
    op.create_index(f"ix_{_ENTRIES}_name", _ENTRIES, ["organization_id", "kind", "name"])


def upgrade() -> None:
    conn = op.get_bind()
    missing = [table for table in DOMAIN_FIELDS if not _has_table(conn, table)]
    entries_missing = not _has_table(conn, _ENTRIES)
    if missing or entries_missing:
        terminate_lock_holders(conn, "organizations")
        set_lock_timeout(conn)
        for table in missing:
            _create(table)
        if entries_missing:
            _create_entries()
    # Commits the CREATE TABLEs first: each organization's copy is its own short transaction.
    with op.get_context().autocommit_block():
        copy_profile_settings(op.get_bind())
        strip_profile_settings(op.get_bind())
        strip_record_lists(op.get_bind())
        copy_inventory_entries(op.get_bind())
        strip_inventory_lists(op.get_bind())


def downgrade() -> None:
    with op.get_context().autocommit_block():
        copy_inventory_entries_back(op.get_bind())
        copy_settings_back(op.get_bind())
    conn = op.get_bind()
    for table in (_ENTRIES, *DOMAIN_FIELDS):
        if _has_table(conn, table):
            terminate_lock_holders(conn, table)
            set_lock_timeout(conn)
            op.execute(f"DROP TABLE IF EXISTS {table}")
