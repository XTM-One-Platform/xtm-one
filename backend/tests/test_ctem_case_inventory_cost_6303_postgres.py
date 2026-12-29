# SPDX-License-Identifier: Apache-2.0

"""#6303 on PostgreSQL: what one open of a patch case reads from the inventory does not follow its installations.

``organization_assets.fields`` is stored compressed, out of the row. A read that names the operating system family on
the rows of a join unpacks it once per installation: the blocks of the statements the page really runs are measured.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_asset_table as asset_table
from tests.test_ctem_case_plan_reads_6303_postgres import _case, _database, _world
from tests.test_ctem_signal_filter_keys_6880_postgres import _blocks

pytestmark = pytest.mark.integration

ASSETS = 500
#: Installations of the case's product on each asset, one version each.
PER_ASSET = 24
#: One unpacking of each asset's record takes about 3 blocks; one per installation took over 36,000 here.
MAX_BLOCKS = 6_000

_ASSETS = text(
    "INSERT INTO organization_assets (id, organization_id, canonical_key, name, name_key, fields)"
    " SELECT gen_random_uuid(), CAST(:org AS uuid), 'big-' || n, 'big-' || n, 'big-' || n,"
    " (SELECT jsonb_object_agg('field_' || f, jsonb_build_object('value', md5(n::text || '-' || f), 'candidates',"
    "   md5(f::text || '+' || n) || md5(n::text || '/' || f))) FROM generate_series(1, 40) f)"
    " || jsonb_build_object('os_family', jsonb_build_object('value', 'Windows', 'source', 'edr'),"
    "   'os_version', jsonb_build_object('value', '10.0.26100.' || n, 'source', 'edr'))"
    " FROM generate_series(1, CAST(:assets AS integer)) n"
)
_INSTALLED = text(
    "INSERT INTO organization_asset_software (id, organization_id, asset_id, vendor, vendor_key, product, product_key,"
    " version, cpe, purl, install_date, raw_vendor, raw_product, install_path, first_seen_at, last_seen_at, sources)"
    " SELECT gen_random_uuid(), a.organization_id, a.id, 'Google', 'google', 'Google Chrome', 'google chrome',"
    " '149.' || s, '', '', '', 'Google', 'Google Chrome', '', now(), now(), '[\"edr\"]'"
    " FROM organization_assets a CROSS JOIN generate_series(1, CAST(:per AS integer)) s WHERE a.name LIKE 'big-%'"
)


async def test_an_open_unpacks_the_record_of_an_asset_once_not_once_per_installation() -> None:
    async with _database() as db, db.sessions() as session:
        org = await _world(session)
        await session.execute(_ASSETS, {"org": org, "assets": ASSETS})
        await session.execute(_INSTALLED, {"per": PER_ASSET})
        await session.commit()
        for table in ("organization_assets", "organization_asset_software"):
            await session.execute(text(f"ANALYZE {table}"))
        await session.commit()
        case = await _case(session, org, {"Google Chrome": "150.0", "Windows 11 version 24H2": "10.0.26100.9000"})
        issues = [{"assets": ["big-1", "big-2"], "open": True}]

        async def opened(db_session: Any) -> Any:
            running = await versions.patch_versions(db_session, case, with_devices=True)
            return running, await asset_table.affected_for_case(db_session, case, {"issues": issues})

        (running, affected), blocks = await _blocks(db, session, opened)
        # The answer is the page's: every asset below the fix joins the two the issues name.
        assert running is not None
        assert affected["version_source"] == "inventory" and affected["asset_count"] >= ASSETS
        assert blocks < MAX_BLOCKS, f"{blocks} blocks"
