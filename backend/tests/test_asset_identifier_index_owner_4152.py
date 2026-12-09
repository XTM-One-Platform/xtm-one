"""The identifier index reads the owner alone out of an asset's ``fields`` (#4152)."""

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.models.organization_asset import OrganizationAsset
from app.services import organization_asset_store as asset_store


def _sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


def test_owner_value_reads_the_owner_value_path_only():
    sql = _sql(select(asset_store.owner_value(OrganizationAsset.fields)))
    # The same JSONB path read ``inventory_platforms`` uses for ``os_family``.
    assert "organization_assets.fields[" in sql
    assert "->>" in sql


def test_identifier_index_selects_no_whole_fields_column():
    statement = select(
        OrganizationAsset.id,
        OrganizationAsset.name,
        OrganizationAsset.name_key,
        asset_store.owner_value(OrganizationAsset.fields),
    )
    sql = _sql(statement)
    head = sql.split(" FROM ", 1)[0]
    # Only the extracted owner leaves the database, never the whole JSONB of every asset.
    assert "organization_assets.fields," not in head
    assert not head.rstrip().endswith("organization_assets.fields")
