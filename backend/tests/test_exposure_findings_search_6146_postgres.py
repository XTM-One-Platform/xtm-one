"""#6146 on PostgreSQL: a CVE search over a large findings table answers in time, by its index.

200,000 findings in one organization. ``query="CVE-2025-55752"`` (one match) returns it with its total in under
2 s and the plan reads ``ix_exposure_findings_org_finding_key``; a CVE that matches nothing answers an empty page
and a total of 0 in the same bound; a text search past its count bound answers the page with ``total: null``;
the count cap answers ``total_capped``.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from app.services import exposure_findings
from tests.scratch_database import ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

ROWS = 200_000
CVE = "CVE-2025-55752"
BOUND_S = 2.0


@asynccontextmanager
async def _database() -> AsyncIterator[tuple[ScratchDatabase, uuid.UUID, AsyncSession]]:
    async with scratch_database("search6146", tables=[Base.metadata.tables["exposure_findings"]]) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.commit()
        async with db.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
                    " asset_key, finding_key, kind, state, title, main_value, identity_keys, asset_quality,"
                    " first_seen_at, last_seen_at, created_at, updated_at)"
                    " SELECT gen_random_uuid(), :org, 'tenable', 'sync', 'int-1', 'host-' || g,"
                    " 'CVE-2020-' || (100000 + g), 'vulnerability', 'open', 'Finding ' || g,"
                    " 'CVE-2020-' || (100000 + g), '[]', 'weak',"
                    " now() - g * interval '1 second', now() - g * interval '1 second', now(), now()"
                    " FROM generate_series(1, :n) AS g"
                ),
                {"org": org, "n": ROWS},
            )
            await conn.execute(
                text(
                    "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
                    " asset_key, finding_key, kind, state, title, main_value, identity_keys, asset_quality,"
                    " first_seen_at, last_seen_at, created_at, updated_at)"
                    " VALUES (gen_random_uuid(), :org, 'tenable', 'sync', 'int-1', 'web-01', :cve, 'vulnerability',"
                    " 'open', 'Apache Tomcat', :cve, '[]', 'weak', now() - interval '1 day', now() - interval '1 day',"
                    " now(), now())"
                ),
                {"org": org, "cve": CVE},
            )
            await conn.execute(text("ANALYZE exposure_findings"))
        async with db.sessions() as session:
            yield db, org, session


def _flt(query: str) -> exposure_findings.FindingFilter:
    return exposure_findings.FindingFilter(states=("open",), query=query)


async def test_a_cve_search_answers_its_one_match_and_total_in_time_by_the_index() -> None:
    async with _database() as (db, org, session):
        started = time.monotonic()
        page = await exposure_findings.list_findings(
            session, org, _flt(CVE.lower()), limit=20, count_cap=1000, count_timeout_ms=5000
        )
        elapsed = time.monotonic() - started
        assert [f["finding_key"] for f in page["findings"]] == [CVE]
        assert page["total"] == 1 and "total_capped" not in page
        assert elapsed < BOUND_S, f"the CVE search took {elapsed:.2f}s"

        query = select(ExposureFinding.id).where(*exposure_findings.filter_clauses(org, _flt(CVE)))
        sql = str(query.compile(dialect=db.engine.dialect, compile_kwargs={"literal_binds": True}))
        plan = await session.execute(text(f"EXPLAIN {sql}"))
        assert "ix_exposure_findings_org_finding_key" in "\n".join(row[0] for row in plan.all())


async def test_a_cve_that_matches_nothing_answers_an_empty_page_and_zero_in_time() -> None:
    async with _database() as (_db, org, session):
        started = time.monotonic()
        page = await exposure_findings.list_findings(
            session, org, _flt("CVE-1999-0001"), limit=20, count_cap=1000, count_timeout_ms=5000
        )
        assert time.monotonic() - started < BOUND_S
        assert page["findings"] == [] and page["total"] == 0 and page["next_cursor"] is None


async def test_a_text_search_past_its_count_bound_answers_the_page_with_a_null_total() -> None:
    async with _database() as (_db, org, session):
        page = await exposure_findings.list_findings(session, org, _flt("finding"), limit=5, count_timeout_ms=1)
        assert len(page["findings"]) == 5
        assert page["total"] is None
        # The session's own statement timeout is back after the bounded count.
        assert (await session.execute(text("SHOW statement_timeout"))).scalar() != "1ms"


async def test_the_count_cap_answers_total_capped() -> None:
    async with _database() as (_db, org, session):
        page = await exposure_findings.list_findings(session, org, _flt("finding 1"), limit=5, count_cap=50)
        assert page["total"] == 50 and page["total_capped"] is True
