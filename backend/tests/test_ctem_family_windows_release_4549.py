# SPDX-License-Identifier: Apache-2.0

"""#4549: a Windows release id, installation type or edition phrase never splits a (CVE, family) signal.

- ``software_family`` drops a release id written after ``version`` (``version 1607``, ``version 22h2``),
  the word ``version`` left without it, a bracketed installation type (``(server core installation)``)
  and an ``, <id> edition`` phrase; a bare release integer not after ``version`` stays (#3162);
- the 11 OpenCTI ``has`` deliveries of one Patch Tuesday CVE give 4 inside signals, every source
  name that is not its own family kept as a version (9 of the 11, #3162);
- the boot repair merges the split keys to those 4 keys, leaves a signal in a case untouched, and a
  second run does nothing.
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

CVE = "CVE-2026-454901"
NOW = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)

#: The Software names OpenCTI wrote for one Patch Tuesday CVE, as the listener reads them.
PATCH_TUESDAY = [
    "Windows 10 Version 22H2 for 32-bit Systems",
    "Windows 10 Version 1607 for x64-based Systems",
    "Windows 10 Version 1809 for x64-based Systems",
    "Windows 10 Version 21H2 for ARM64-based Systems",
    "Windows 11 Version 23H2 for x64-based Systems",
    "Windows 11 Version 24H2 for ARM64-based Systems",
    "Windows 11 Version 26H1 for x64-based Systems",
    "Windows Server 2016",
    "Windows Server 2016 (Server Core installation)",
    "Windows Server 2019",
    "Windows Server 2019 (Server Core installation)",
]


@pytest.mark.parametrize(
    ("ref", "family"),
    [
        ("Windows 10 Version 22H2", "windows 10"),
        ("Windows 10 Version 1607", "windows 10"),
        ("Windows 10 Version 1809", "windows 10"),
        ("Windows 10 Version 1607 for 32-bit Systems", "windows 10"),
        ("Windows Server 2016 (Server Core installation)", "windows server 2016"),
        ("Windows Server 2022, 23H2 Edition (Server Core installation)", "windows server 2022"),
        ("Windows 11 Version 24H2 for x64-based Systems", "windows 11"),
        ("Windows 10 Version 1607 10.0.14393.0 (<10.0.14393.8519)", "windows 10"),
        ("Windows Server 2012 R2 (Server Core installation)", "windows server 2012 r2"),
        ("Windows 10", "windows 10"),
    ],
)
def test_software_family_drops_windows_release_ids_and_installation_types(ref: str, family: str) -> None:
    assert pa.software_family(ref) == family


@pytest.mark.parametrize(
    ("ref", "family"),
    [
        ("windows 11", "windows 11"),
        ("Windows Server 2019", "windows server 2019"),
        ("sharepoint server 2019", "sharepoint server 2019"),
        ("Microsoft SQL Server 2022 (GDR) 16.0.0 (<16.0.1135.2)", "microsoft sql server 2022"),
        ("linux bbe7bd722bfa", "linux"),
        ("office 2016 x86", "office 2016"),
        ("Microsoft Edge (Chromium-based)", "microsoft edge (chromium-based)"),
        ("acme 1234567", "acme 1234567"),
    ],
)
def test_the_earlier_families_are_unchanged(ref: str, family: str) -> None:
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


def test_one_patch_tuesday_cve_gives_one_inside_signal_with_every_windows_product() -> None:
    recorded = [opencti.signal(_row(), _delivery(name, n)) for n, name in enumerate(PATCH_TUESDAY)]
    assert all(r is not None for r in recorded)
    # #6301: one signal per CVE; each release family is a product of its evidence.
    assert {r["dedupe_key"] for r in recorded if r} == {f"new_vulnerability:opencti:{CVE}"}
    families = sorted({f.lower() for r in recorded if r for f in r["evidence"]["software"]})
    assert families == ["windows 10", "windows 11", "windows server 2016", "windows server 2019"]
    by_key: dict[str, dict[str, Any]] = {}
    for r in recorded:
        assert r is not None
        by_key[r["dedupe_key"]] = signals.merge_evidence(by_key.get(r["dedupe_key"], {}), r["evidence"])
    # A name that is its own family (``Windows Server 2019``) records no version (#3162): every other
    # source name is kept and counted once.
    versioned = [name for name in PATCH_TUESDAY if pa.software_family(name) != name.strip().lower()]
    assert len(versioned) == 9
    assert sum(e.get(signals.SOFTWARE_VERSIONS_TOTAL_EVIDENCE, 0) for e in by_key.values()) == len(versioned)
    kept = {v for e in by_key.values() for v in e.get(signals.SOFTWARE_VERSIONS_EVIDENCE, [])}
    assert kept == set(versioned)


def test_the_repair_version_is_bumped_for_the_new_rule() -> None:
    # #5677 bumped it again for build tags; the repair still merges the #4549 siblings.
    assert repair.UPGRADE_REPAIR_VERSION == "5677"
    assert repair.UPGRADE_MARKER_KEY.endswith(":5677")


def _split(org: uuid.UUID, family: str, source: str, n: int, **kw: Any) -> CtemSignal:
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
        state=kw.pop("state", "new"),
        decision=kw.pop("decision", {"reason_code": "version_not_verified", "outcome": "to_validate"}),
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=seen,
        last_seen_at=seen,
        observed_at=seen,
        seen_count=1,
        **kw,
    )


def test_the_corrected_key_drops_the_release_id_and_the_installation_type() -> None:
    org = uuid.uuid4()
    row = _split(org, "windows 10 version 1607", "Windows 10 Version 1607 for x64-based Systems", 1)
    assert repair.corrected_key(row) == f"new_vulnerability:opencti:{CVE}|windows 10"
    core = _split(org, "windows server 2016 (server core installation)", PATCH_TUESDAY[8], 1)
    assert repair.corrected_key(core) == f"new_vulnerability:opencti:{CVE}|windows server 2016"
    assert repair.corrected_key(_split(org, "windows server 2019", "Windows Server 2019", 1)) is None


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemfamilywindows4549", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.integration
async def test_the_repair_merges_the_split_windows_keys_and_runs_once() -> None:
    split = [
        ("windows 10 version", "Windows 10 Version 22H2 for 32-bit Systems"),
        ("windows 10 version 1607", "Windows 10 Version 1607 for x64-based Systems"),
        ("windows 10 version 1809", "Windows 10 Version 1809 for x64-based Systems"),
        ("windows 11 version", "Windows 11 Version 23H2 for x64-based Systems"),
        ("windows server 2016", "Windows Server 2016"),
        ("windows server 2016 (server core installation)", "Windows Server 2016 (Server Core installation)"),
        ("windows server 2019", "Windows Server 2019"),
    ]
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            for n, (family, source) in enumerate(split, start=1):
                session.add(_split(org.id, family, source, n))
            held = _split(
                org.id,
                "windows server 2019 (server core installation)",
                "Windows Server 2019 (Server Core installation)",
                9,
                # A signal a person dismissed is held by the repair; ``case_opened`` would need a case
                # (ck_ctem_signals_case_opened_has_case), which the predicate already covers by case_id.
                state="discarded",
                decision={"reason_code": "dismissed_by_user", "outcome": "discarded"},
            )
            session.add(held)
            await session.commit()
            org_id, held_id = org.id, held.id
        async with sessions() as session:
            done = await repair.repair_split_family_keys(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert done["kept_held"] == 1
        async with sessions() as session:
            again = await repair.repair_split_family_keys(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert (again["groups"], again["merged"], again["renamed"]) == (0, 0, 0)
        async with sessions() as session:
            rows = list((await session.execute(select(CtemSignal))).scalars())
        kept = {r.dedupe_key.rpartition("|")[2]: r for r in rows if r.id != held_id}
        assert sorted(kept) == ["windows 10", "windows 11", "windows server 2016", "windows server 2019"]
        assert kept["windows 10"].seen_count == 3
        assert len(kept["windows 10"].evidence[signals.SOFTWARE_VERSIONS_EVIDENCE]) == 3
        assert kept["windows server 2016"].seen_count == 2
        held_row = next(r for r in rows if r.id == held_id)
        assert held_row.dedupe_key.endswith("|windows server 2019 (server core installation)")
