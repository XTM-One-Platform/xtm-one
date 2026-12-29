# SPDX-License-Identifier: Apache-2.0

"""#5677 reopened on PostgreSQL: the boot repair itself merges the build-tag siblings.

The first #5677 fix (#5683) bumped the repair version, but on a large tenant the boot repair's first
page (20,000 rows sorted on ``dedupe_key`` alone) hit the statement timeout, the whole run stopped and
nothing merged. Now:

- the repair pages in the order of the unique index ``(organization_id, recorded_by, dedupe_key)`` and
  merges the ``ggml llama.cpp b<N> (b<N>)`` siblings of one CVE into the ``ggml llama.cpp`` family
  signal, across pages, every build kept as a version;
- :func:`run_upgrade_repair` merges them at boot, and an organization whose repair fails is logged,
  the next one still repaired and the marker left unwritten so the next boot tries again.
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
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.repairs import family_key_repair as repair
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
CVE = "CVE-2024-58400"
FAMILY_KEY = f"new_vulnerability:opencti:{CVE}|ggml llama.cpp"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemfamilykeyrepair5677", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _build(org: uuid.UUID, build: int, **kw: Any) -> CtemSignal:
    """A signal the listener keyed before #5677: one per build tag, as seen in production."""
    name = f"ggml llama.cpp b{build} (b{build})"
    seen = NOW - timedelta(minutes=build % 50)
    return CtemSignal(
        organization_id=org,
        trigger_path="new_vulnerability",
        lens="world",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref=CVE,
        dedupe_key=f"new_vulnerability:opencti:{CVE}|{name}",
        evidence={"software": [name]},
        state="new",
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=seen,
        last_seen_at=seen,
        observed_at=seen,
        seen_count=1,
        **kw,
    )


async def _seed(sessions: async_sessionmaker, builds: range, role: str = "primary") -> uuid.UUID:
    async with sessions() as session:
        relationship = None if role == "primary" else "subsidiary"
        org = Organization(id=uuid.uuid4(), name=f"Org {role}", role=role, relationship=relationship)
        session.add(org)
        await session.flush()
        session.add_all([_build(org.id, n) for n in builds])
        await session.commit()
        return org.id


async def test_the_build_tag_siblings_merge_into_one_family_signal_across_pages() -> None:
    builds = range(2900, 2925)
    async with _database() as sessions:
        org_id = await _seed(sessions, builds)
        async with sessions() as session:
            done = await repair.repair_split_family_keys(session, org_id, dry_run=False, limit=4, now=NOW)
            await session.commit()
        assert (done["scanned"], done["groups"], done["merged"], done["renamed"]) == (25, 1, 24, 1)
        async with sessions() as session:
            rows = list((await session.execute(select(CtemSignal))).scalars())
        assert [r.dedupe_key for r in rows] == [FAMILY_KEY]
        assert rows[0].seen_count == 25
        assert rows[0].evidence["software"] == ["ggml llama.cpp"]
        assert set(rows[0].evidence["software_versions"]) == {f"ggml llama.cpp b{n} (b{n})" for n in builds}
        async with sessions() as session:
            again = await repair.repair_split_family_keys(session, org_id, dry_run=False, limit=4, now=NOW)
            await session.commit()
        assert (again["groups"], again["merged"], again["renamed"]) == (0, 0, 0)


async def test_the_boot_repair_merges_them_and_a_failed_organization_leaves_the_marker_unwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.database as database

    async with _database() as sessions:
        good = await _seed(sessions, range(3300, 3310))
        broken = await _seed(sessions, range(3400, 3403), role="tracked")
        marked: list[bool] = []
        real = repair.repair_split_family_keys

        async def _repair(db: Any, organization_id: uuid.UUID, **kw: Any) -> dict[str, Any]:
            if organization_id == broken:
                raise RuntimeError("canceling statement due to statement timeout")
            return await real(db, organization_id, **kw)

        async def _not_done() -> bool:
            return False

        async def _mark() -> None:
            marked.append(True)

        async def _attempt() -> bool:
            return True

        monkeypatch.setattr(database, "maintenance_session", sessions)
        monkeypatch.setattr(repair, "repair_split_family_keys", _repair)
        monkeypatch.setattr(repair, "_upgrade_done", _not_done)
        monkeypatch.setattr(repair, "_claim_attempt", _attempt)
        monkeypatch.setattr(repair, "_mark_upgrade_done", _mark)

        totals = await repair.run_upgrade_repair()

        assert (totals["organizations"], totals["groups"], totals["merged"], totals["renamed"]) == (1, 1, 9, 1)
        assert marked == [], "a failed organization leaves the marker unwritten, so the next boot tries again"
        async with sessions() as session:
            keys = list(
                (
                    await session.execute(select(CtemSignal.dedupe_key).where(CtemSignal.organization_id == good))
                ).scalars()
            )
        assert keys == [FAMILY_KEY]

        monkeypatch.setattr(repair, "repair_split_family_keys", real)
        totals = await repair.run_upgrade_repair()
        assert (totals["organizations"], totals["merged"], totals["renamed"]) == (2, 2, 1)
        assert marked == [True]
