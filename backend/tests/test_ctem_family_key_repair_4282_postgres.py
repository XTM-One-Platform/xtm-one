# SPDX-License-Identifier: Apache-2.0

"""#4282 on PostgreSQL: the one-off merge of the (CVE, family) signals a range suffix split.

Seventeen sibling signals of one CVE, one per Windows build, merge into one family signal:
the dry run counts and writes nothing; the real run keeps one row with every version and the
summed sighting count; a signal in a case is never merged away; a second run finds nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.repairs import family_key_repair as repair
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
CVE = "CVE-2026-119969"
FAMILY_KEY = f"new_vulnerability:opencti:{CVE}|windows server 2019"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemfamilykeyrepair", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _split(org: uuid.UUID, n: int, **kw: Any) -> CtemSignal:
    source = f"Windows Server 2019 10.0.17763.{n} (<10.0.17763.9487)"
    seen = NOW - timedelta(days=n)
    return CtemSignal(
        organization_id=org,
        trigger_path="new_vulnerability",
        lens="world",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref=CVE,
        dedupe_key=f"new_vulnerability:opencti:{CVE}|windows server 2019 10.0.17763.{n} (",
        evidence={"software": [f"windows server 2019 10.0.17763.{n} ("], "software_versions": [source]},
        state="to_validate",
        decision={"reason_code": "version_not_verified", "outcome": "to_validate"},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=seen,
        last_seen_at=seen,
        observed_at=seen,
        seen_count=2,
        **kw,
    )


def test_the_corrected_key_drops_the_build_and_the_bracket() -> None:
    row = _split(uuid.uuid4(), 3)
    assert repair.corrected_key(row) == FAMILY_KEY
    row.dedupe_key = FAMILY_KEY
    assert repair.corrected_key(row) is None


async def test_seventeen_split_siblings_merge_into_one_family_signal() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            case = CtemCase(organization_id=org.id, title="Patch", remediation_kind="upgrade", keys=["k"], state="new")
            session.add(case)
            await session.flush()
            session.add_all([_split(org.id, n) for n in range(17)])
            session.add(_split(org.id, 40, case_id=case.id))
            await session.commit()
            org_id = org.id
        async with sessions() as session:
            dry = await repair.repair_split_family_keys(session, org_id, now=NOW)
            await session.commit()
        assert (dry["dry_run"], dry["groups"], dry["merged"], dry["renamed"], dry["kept_held"]) == (True, 1, 16, 1, 1)
        async with sessions() as session:
            assert len(list((await session.execute(select(CtemSignal.id))).scalars())) == 18
        async with sessions() as session:
            done = await repair.repair_split_family_keys(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert (done["merged"], done["renamed"]) == (16, 1)
        async with sessions() as session:
            rows = list((await session.execute(select(CtemSignal))).scalars())
        assert len(rows) == 2
        family = next(r for r in rows if r.dedupe_key == FAMILY_KEY)
        assert family.seen_count == 34
        assert len(family.evidence["software_versions"]) == 17
        assert family.first_seen_at == NOW - timedelta(days=16) and family.last_seen_at == NOW
        assert any(r.case_id is not None for r in rows), "a signal in a case is never merged away"
        async with sessions() as session:
            again = await repair.repair_split_family_keys(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert (again["merged"], again["renamed"]) == (0, 0)


async def test_a_small_page_reads_every_row_and_merges_into_a_family_signal_on_another_page() -> None:
    """Review of #4336: pages beyond the first are read in one call; an existing family row is the target."""
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            family = _split(org.id, 50)
            family.dedupe_key = FAMILY_KEY
            family.evidence = {"software": ["windows server 2019"]}
            session.add(family)
            session.add_all([_split(org.id, n) for n in range(7)])
            await session.commit()
            org_id = org.id
        async with sessions() as session:
            done = await repair.repair_split_family_keys(session, org_id, dry_run=False, limit=2, now=NOW)
            await session.commit()
        assert (done["scanned"], done["groups"], done["merged"], done["renamed"]) == (8, 1, 7, 0)
        assert "more" not in done
        async with sessions() as session:
            rows = list((await session.execute(select(CtemSignal))).scalars())
        assert [r.dedupe_key for r in rows] == [FAMILY_KEY]
        assert rows[0].seen_count == 16
