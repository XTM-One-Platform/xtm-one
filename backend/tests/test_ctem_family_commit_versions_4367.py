# SPDX-License-Identifier: Apache-2.0

"""#4367: a commit id, a range bound that is one, or a placeholder version never splits a (CVE, family) signal.

- ``software_family`` drops a trailing hex commit id (bare, in a range or in brackets) and a placeholder
  version (``0``, ``0.0``, ``*``, ``-``), and keeps a release integer (``windows 11``);
- two OpenCTI ``has`` deliveries for one CVE whose software names two Linux commits are one signal,
  both versions merged into its evidence;
- the #4282 repair merges the signals split before the fix: dry run one group, then one signal with the
  sighting counts summed and every version kept.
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
from app.integrations.providers.opencti import deliveries as opencti
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services import ctem_family_key_repair as repair
from app.services import ctem_primary_assets as pa
from app.services import ctem_signal_listeners as listeners
from app.services import ctem_signals as signals
from app.services.ctem.signals import listener
from tests.scratch_database import ALL_TABLES, scratch_database

CVE = "CVE-2026-436701"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
FAMILY_KEY = f"new_vulnerability:opencti:{CVE}|linux"


@pytest.mark.parametrize(
    ("ref", "family"),
    [
        ("linux bbe7bd722bfaea36aab3da6cc60fb4a05c644643", "linux"),
        ("linux 42f0d3d8aa (<c741433faa)", "linux"),
        ("linux b8c56a3f11 (b8c56a3f11)", "linux"),
        ("Linux 6931d21f4c (<aa69918b2e)", "linux"),
        ("libexpat 0 (<=2.8.3)", "libexpat"),
        ("libexpat 0.0", "libexpat"),
        ("libexpat *", "libexpat"),
        ("libexpat -", "libexpat"),
        ("windows 11", "windows 11"),
        ("sharepoint server 2019", "sharepoint server 2019"),
        ("google chrome 107.0.5261.0", "google chrome"),
        ("office 2016", "office 2016"),
    ],
)
def test_software_family_drops_commit_ids_and_placeholder_versions(ref: str, family: str) -> None:
    assert pa.software_family(ref) == family


def test_a_hex_word_without_a_digit_or_a_long_integer_is_never_a_commit() -> None:
    assert pa.software_family("acme cafebabe") == "acme cafebabe"
    assert pa.software_family("acme 1234567") == "acme 1234567"


def _row() -> listener.Listener:
    return next(
        r
        for r in listeners.LISTENERS
        if r.trigger_path == "new_vulnerability" and r.provider == "opencti" and "relationship:has" in r.object_types
    )


def _delivery(software: str, n: int) -> dict[str, Any]:
    return {
        "type": "create",
        "data": {
            "type": "relationship",
            "relationship_type": "has",
            "id": f"relationship--{n:08d}",
            "target_ref": "vulnerability--0001",
            "extensions": {
                opencti.OPENCTI_EXTENSION: {"id": f"internal-{n}", "source_value": software, "target_value": CVE}
            },
        },
    }


def test_two_linux_commits_of_one_cve_are_one_signal_with_both_versions() -> None:
    first = opencti.signal(_row(), _delivery("linux bbe7bd722bfaea36aab3da6cc60fb4a05c644643", 1))
    second = opencti.signal(_row(), _delivery("linux 6931d21f4c (<aa69918b2e)", 2))
    assert first is not None and second is not None
    assert first["dedupe_key"] == second["dedupe_key"]
    assert first["evidence"]["software"] == ["linux"]
    merged = signals.merge_evidence(signals.merge_evidence({}, first["evidence"]), second["evidence"])
    assert merged[signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 2
    assert len(merged[signals.SOFTWARE_VERSIONS_EVIDENCE]) == 2


def _split(org: uuid.UUID, family: str, n: int, **kw: Any) -> CtemSignal:
    seen = NOW - timedelta(days=n)
    return CtemSignal(
        organization_id=org,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref=CVE,
        dedupe_key=f"new_vulnerability:opencti:{CVE}|{family}",
        evidence={"software": [family]},
        state="to_validate",
        decision={"reason_code": "version_not_verified", "outcome": "to_validate"},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=seen,
        last_seen_at=seen,
        observed_at=seen,
        seen_count=1,
        **kw,
    )


def test_the_corrected_key_drops_the_commit() -> None:
    row = _split(uuid.uuid4(), "linux bbe7bd722bfaea36aab3da6cc60fb4a05c644643", 1)
    assert repair.corrected_key(row) == FAMILY_KEY
    row = _split(uuid.uuid4(), "linux 42f0d3d8aa (<c741433faa)", 1)
    assert repair.corrected_key(row) == FAMILY_KEY


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemfamilycommit4367", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.integration
async def test_the_repair_merges_two_commit_split_signals_into_one() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            session.add(_split(org.id, "linux bbe7bd722bfaea36aab3da6cc60fb4a05c644643", 1))
            session.add(_split(org.id, "linux 6931d21f4c (<aa69918b2e)", 2))
            await session.commit()
            org_id = org.id
        async with sessions() as session:
            dry = await repair.repair_split_family_keys(session, org_id, now=NOW)
            await session.commit()
        assert (dry["dry_run"], dry["groups"], dry["merged"], dry["renamed"]) == (True, 1, 1, 1)
        async with sessions() as session:
            done = await repair.repair_split_family_keys(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert (done["groups"], done["merged"]) == (1, 1)
        async with sessions() as session:
            rows = list((await session.execute(select(CtemSignal))).scalars())
        assert [r.dedupe_key for r in rows] == [FAMILY_KEY]
        assert rows[0].seen_count == 2
        assert rows[0].evidence["software"] == ["linux"]
        assert len(rows[0].evidence[signals.SOFTWARE_VERSIONS_EVIDENCE]) == 2
