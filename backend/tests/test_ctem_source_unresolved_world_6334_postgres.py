# SPDX-License-Identifier: Apache-2.0

"""#6334 on PostgreSQL: the acceptance tests of the issue.

- An OpenCTI source with 10 world-lens CVE signals and 10 inside-lens ``has`` signals for software the organization
  does not run, all ``to_validate`` / ``subject_unresolved``, plus 1 signal naming an unknown host: the check passes
  (1 asset-naming signal is under the minimum of 5).
- An Aikido source with 6 of 10 signals naming repository ids the inventory does not know still fails (#5579).
- The upgrade repair moves the unresolved ``has`` signals to the world lens, a resolved one back inside, once.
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
from app.services.ctem.repairs import has_lens_repair as lens_repair
from app.services.health import platform_checks as checks
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 20, 13, 0, tzinfo=UTC)
UNRESOLVED = {"reason_code": "subject_unresolved", "outcome": "to_validate"}


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemsourceworld6334", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _signal(org: uuid.UUID, key: str, **kw: Any) -> CtemSignal:
    seen = NOW - timedelta(hours=1)
    values: dict[str, Any] = {
        "organization_id": org,
        "trigger_path": "new_vulnerability",
        "lens": "world",
        "source_provider": "opencti",
        "subject_kind": "vulnerability",
        "subject_ref": key,
        "dedupe_key": key,
        "evidence": {"stix_type": "vulnerability"},
        "state": "to_validate",
        "decision": UNRESOLVED,
        "recorded_via": "listener",
        "recorded_by": "system",
        "first_seen_at": seen,
        "last_seen_at": seen,
        "observed_at": seen,
        "created_at": seen,
        "seen_count": 1,
    }
    values.update(kw)
    return CtemSignal(**values)


def _has(org: uuid.UUID, n: int, **kw: Any) -> CtemSignal:
    values: dict[str, Any] = {
        "lens": "inside",
        "evidence": {"stix_type": "relationship:has", "software": [f"acme dsp firmware {n}"]},
    }
    values.update(kw)
    return _signal(org, f"has-{n}", **values)


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


@pytest.fixture(autouse=True)
def _no_close_out(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_close_out(_db: Any, _check_id: str, _results: Any) -> list[Any]:
        return []

    monkeypatch.setattr(checks, "close_out", no_close_out)


async def test_opencti_world_intelligence_never_fails_the_check_and_aikido_unknown_ids_still_do() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add_all([_signal(org, f"CVE-2026-{n:04d}") for n in range(10)])
            session.add_all([_has(org, n) for n in range(10)])
            session.add(
                _signal(org, "host-1", subject_kind="asset", lens="outside", evidence={"hostnames": ["ghost-host"]})
            )
            # #5579: an Aikido source naming repositories by ids the inventory does not know: 6 of 10 unresolved.
            for n in range(10):
                parked = n < 6
                session.add(
                    _signal(
                        org,
                        f"aikido-{n}",
                        source_provider="aikido",
                        trigger_path="code_flaw",
                        lens="inside",
                        subject_kind="code",
                        evidence={"unresolved_source_ids": [f"repo-{n}"]} if parked else {"repository": f"o/r{n}"},
                        state="to_validate" if parked else "confirmed",
                        decision=UNRESOLVED if parked else {"reason_code": "in_scope"},
                    )
                )
            # Outside the window: never read.
            session.add(_signal(org, "old", subject_kind="asset", created_at=NOW - timedelta(days=2)))
            await session.commit()
        async with sessions() as session:
            results = await checks.ctem_source_unresolved(session, NOW)
    by_source = {r.subject["source"]: r for r in results}
    assert by_source["opencti"].failing is False
    assert by_source["opencti"].evidence["values"] == {"source": "opencti", "signals": 1, "unresolved": 1}
    assert by_source["aikido"].failing is True
    assert by_source["aikido"].evidence["values"] == {"source": "aikido", "signals": 10, "unresolved": 6}
    assert "does not bring" not in by_source["aikido"].recommendation


async def test_the_upgrade_repair_settles_the_lens_of_the_has_signals_once() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add_all([_has(org, n) for n in range(3)])
            session.add(_has(org, 9, lens="world", state="confirmed", decision={"reason_code": "in_scope"}))
            session.add(_has(org, 10, state="new", decision=None))
            session.add(_signal(org, "sighting", lens="inside", evidence={"stix_type": "sighting"}))
            await session.commit()
        async with sessions() as session:
            assert await lens_repair.relabel_has_lens(session) == {"to_world": 3, "to_inside": 1}
        async with sessions() as session:
            lenses = {r.subject_ref: r.lens for r in (await session.execute(select(CtemSignal))).scalars()}
        assert [lenses[f"has-{n}"] for n in range(3)] == ["world"] * 3
        assert lenses["has-9"] == "inside"
        assert lenses["has-10"] == "inside", "an undecided signal keeps its lens"
        assert lenses["sighting"] == "inside", "a sighting is seen in the organization's data"
        async with sessions() as session:
            assert await lens_repair.relabel_has_lens(session) == {"to_world": 0, "to_inside": 0}
