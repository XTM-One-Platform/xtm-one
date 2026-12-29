# SPDX-License-Identifier: Apache-2.0

"""#4438: a servicing branch or an architecture never splits a (CVE, family) signal.

- ``software_family`` drops a bracketed servicing branch (``(gdr)``, ``(cu28)``, ``(sp3)``, ``(rtm)``) and an
  architecture phrase (``for x64-based systems``, ``x64``) and keeps the release integer (``2022``);
- two OpenCTI ``has`` deliveries for one CVE naming ``... 2022 (GDR) ...`` and
  ``... 2022 for x64-based systems (CU28) ...`` give one dedupe key, both references kept as versions;
- the boot repair merges four split siblings of one CVE into two signals, dry run first.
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

CVE = "CVE-2026-443801"
NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)
GDR_2022 = "Microsoft SQL Server 2022 (GDR) 16.0.0 (<16.0.1135.2)"
CU_2022 = "Microsoft SQL Server 2022 for x64-based systems (CU28) 16.0.0 (<16.0.4195.2)"
GDR_2025 = "Microsoft SQL Server 2025 for x64-based systems (GDR) 17.0.0 (<17.0.1000.7)"
CU_2025 = "Microsoft SQL Server 2025 for x64-based systems (CU11) 17.0.0 (<17.0.4005.7)"


@pytest.mark.parametrize(
    ("ref", "family"),
    [
        (GDR_2022, "microsoft sql server 2022"),
        (CU_2022, "microsoft sql server 2022"),
        (GDR_2025, "microsoft sql server 2025"),
        (CU_2025, "microsoft sql server 2025"),
        ("Windows Server 2016 (SP3)", "windows server 2016"),
        ("SharePoint Server 2019 (RTM) 16.0.0", "sharepoint server 2019"),
        ("Windows 10 for 32-bit Systems 10.0.0", "windows 10"),
        ("Windows 11 for ARM64-based Systems", "windows 11"),
        ("Windows Server 2022 x64 10.0.20348.0", "windows server 2022"),
        ("office 2016 x86", "office 2016"),
        ("windows 11", "windows 11"),
        ("sharepoint server 2019", "sharepoint server 2019"),
        ("office 2016", "office 2016"),
        ("Microsoft Edge (Chromium-based)", "microsoft edge (chromium-based)"),
        ("x64dbg 2024.01", "x64dbg"),
    ],
)
def test_software_family_drops_servicing_branches_and_architectures(ref: str, family: str) -> None:
    assert pa.software_family(ref) == family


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


def test_two_servicing_branches_of_one_release_are_one_signal_with_both_versions() -> None:
    first = opencti.signal(_row(), _delivery(GDR_2022, 1))
    second = opencti.signal(_row(), _delivery(CU_2022, 2))
    assert first is not None and second is not None
    assert first["dedupe_key"] == second["dedupe_key"]
    # #6301: keyed on the CVE alone; the family is in the evidence.
    assert first["dedupe_key"] == f"new_vulnerability:opencti:{CVE}"
    assert first["evidence"]["software"] == ["microsoft sql server 2022"]
    merged = signals.merge_evidence(signals.merge_evidence({}, first["evidence"]), second["evidence"])
    assert merged[signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE] == 2


def test_the_repair_version_is_bumped_for_the_new_rule() -> None:
    # #4549 bumped it again; the rule of #4438 must never fall back to an older marker.
    assert repair.UPGRADE_REPAIR_VERSION not in ("4367", "4282")
    assert repair.UPGRADE_MARKER_KEY.endswith(f":{repair.UPGRADE_REPAIR_VERSION}")


def _split(org: uuid.UUID, family: str, source: str, n: int) -> CtemSignal:
    seen = NOW - timedelta(days=n)
    return CtemSignal(
        organization_id=org,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref=CVE,
        dedupe_key=f"new_vulnerability:opencti:{CVE}|{family}",
        evidence={"software": [family], signals.SOFTWARE_VERSIONS_EVIDENCE: [source]},
        state="to_validate",
        decision={"reason_code": "version_not_verified", "outcome": "to_validate"},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=seen,
        last_seen_at=seen,
        observed_at=seen,
        seen_count=1,
    )


def test_the_corrected_key_drops_the_branch_and_the_architecture() -> None:
    row = _split(uuid.uuid4(), "microsoft sql server 2022 for x64-based systems (cu28)", CU_2022, 1)
    assert repair.corrected_key(row) == f"new_vulnerability:opencti:{CVE}|microsoft sql server 2022"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemfamilybranch4438", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.integration
async def test_the_repair_merges_four_split_siblings_into_two_signals() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            session.add(_split(org.id, "microsoft sql server 2022 (gdr)", GDR_2022, 1))
            session.add(_split(org.id, "microsoft sql server 2022 for x64-based systems (cu28)", CU_2022, 2))
            session.add(_split(org.id, "microsoft sql server 2025 for x64-based systems (gdr)", GDR_2025, 3))
            session.add(_split(org.id, "microsoft sql server 2025 for x64-based systems (cu11)", CU_2025, 4))
            await session.commit()
            org_id = org.id
        async with sessions() as session:
            dry = await repair.repair_split_family_keys(session, org_id, now=NOW)
            await session.commit()
        assert (dry["dry_run"], dry["groups"]) == (True, 2)
        async with sessions() as session:
            done = await repair.repair_split_family_keys(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert done["groups"] == 2
        async with sessions() as session:
            rows = list((await session.execute(select(CtemSignal))).scalars())
        assert sorted(r.dedupe_key for r in rows) == [
            f"new_vulnerability:opencti:{CVE}|microsoft sql server 2022",
            f"new_vulnerability:opencti:{CVE}|microsoft sql server 2025",
        ]
        assert sorted(r.seen_count for r in rows) == [2, 2]
        assert all(len(r.evidence[signals.SOFTWARE_VERSIONS_EVIDENCE]) == 2 for r in rows)
