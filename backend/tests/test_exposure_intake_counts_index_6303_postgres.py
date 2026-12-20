"""#6303 on PostgreSQL: the newest sighting of each intake integration is read on its own index.

``intake_counts`` reads, per integration, its newest open sighting since the start of its latest
counted day (``ORDER BY last_seen_at DESC LIMIT 1``). On ``ix_exposure_findings_org_last_seen`` that
read walked every other integration's sightings backwards and timed out on ctem.one. Seeded with one
integration holding almost every finding and a quiet integration whose last open sighting is old, the
plan of the quiet integration's read uses ``ix_exposure_findings_org_integration_seen``, the answer
equals a raw aggregate, and the read stays well under the statement timeout.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.organization import Organization
from app.services import exposure_finding_counts as counts
from app.services import exposure_findings as ef
from tests.scratch_database import scratch_database

pytestmark = pytest.mark.integration

BUSY = 60_000


async def test_the_newest_sighting_per_integration_is_one_index_descent() -> None:
    tables = [Base.metadata.tables["exposure_findings"], Base.metadata.tables["exposure_finding_counts"]]
    async with scratch_database("intake6303", tables=tables) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.commit()
        now = datetime.now(UTC)
        async with db.engine.begin() as conn:
            # The busy integration: open findings seen every few seconds over the last 2 days, on assets.
            await conn.execute(
                text(
                    "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
                    " asset_key, finding_key, kind, state, title, main_value, identity_keys, asset_quality,"
                    " asset_id, first_seen_at, last_seen_at, created_at, updated_at)"
                    " SELECT gen_random_uuid(), :org, 'tenable', 'sync', 'busy', 'host-' || g, 'F-' || g,"
                    " 'vulnerability', 'open', 'F', 'F', '[]', 'weak', gen_random_uuid(),"
                    " CAST(:now AS timestamptz) - g * interval '3 seconds',"
                    " CAST(:now AS timestamptz) - g * interval '3 seconds', :now, :now"
                    " FROM generate_series(1, :n) AS g"
                ),
                {"org": org, "now": now, "n": BUSY},
            )
            # The quiet integration: a few open findings seen 20 days ago, and closed ones seen since.
            await conn.execute(
                text(
                    "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
                    " asset_key, finding_key, kind, state, title, main_value, identity_keys, asset_quality,"
                    " asset_id, first_seen_at, last_seen_at, created_at, updated_at)"
                    " SELECT gen_random_uuid(), :org, 'defender', 'sync', 'quiet', 'dev-' || g, 'Q-' || g,"
                    " 'vulnerability', CASE WHEN g <= 5 THEN 'open' ELSE 'fixed' END, 'Q', 'Q', '[]', 'weak',"
                    " gen_random_uuid(), :old,"
                    " CASE WHEN g <= 5 THEN CAST(:old AS timestamptz) + g * interval '1 minute' ELSE :now END,"
                    " :now, :now"
                    " FROM generate_series(1, 50) AS g"
                ),
                {"org": org, "now": now, "old": now - timedelta(days=20)},
            )
            await conn.execute(text("ANALYZE exposure_findings"))
        async with db.engine.connect() as conn:
            await conn.run_sync(lambda sync_conn: counts.rebuild(sync_conn.engine))

        async with db.engine.connect() as conn:
            plan = "\n".join(
                row[0]
                for row in (
                    await conn.execute(
                        text(
                            "EXPLAIN SELECT last_seen_at FROM exposure_findings WHERE organization_id = :org"
                            " AND integration_id = 'quiet' AND state = 'open' AND last_seen_at >= :since"
                            " AND (asset_id IS NOT NULL OR upper(asset_key) NOT LIKE 'CVE-%')"
                            " ORDER BY last_seen_at DESC LIMIT 1"
                        ),
                        {"org": org, "since": now - timedelta(days=21)},
                    )
                ).all()
            )
        assert "ix_exposure_findings_org_integration_seen" in plan, plan

        async with db.sessions() as session:
            started = time.monotonic()
            got = await ef.intake_counts(session, org)
            elapsed = time.monotonic() - started
        assert got["quiet"]["findings_30d"] == 5
        assert got["quiet"]["last_seen_at"] == (now - timedelta(days=20) + timedelta(minutes=5)).isoformat()
        assert got["busy"]["findings_30d"] == BUSY
        assert got["busy"]["last_seen_at"] == (now - timedelta(seconds=3)).isoformat()
        assert elapsed < 2.0, elapsed
