# SPDX-License-Identifier: Apache-2.0

"""#6622 on PostgreSQL: a side finding held for its version is decided again once recorded with it.

Through :func:`side_finding_record.record` and the real scope gate: only the organization's profile, its
inventory index and the remote reads are given.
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
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.cases import case_open, side_finding_record
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.scoping import opening_pause
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
CVE = "CVE-2025-21333"
HOST = "LAPT-1"
SERVERS = "Laptops"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemsideversion", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> None:
    async def profile(_db: Any, _org: Any) -> Any:
        return oc.parse_profile(
            {
                "software": [{"product": "Windows Server"}],
                "assets_exposure": [{"name": HOST, "category": "host", "products": ["Windows Server"]}],
                "primary_assets": [{"name": SERVERS, "criticality": "critical"}],
                "prioritization_policy": {"min_primary_asset_criticality": "medium", "kev_always_in": True},
            }
        )

    async def index(*_a: Any, **_k: Any) -> pa.PrimaryAssetIndex:
        label = "windows server"
        reacher = pa.Reacher(name=HOST, keys={HOST.lower()}, products={label: label}, os_family="")
        reacher.links.append((pa.Link(pa.primary_asset_key(SERVERS), "rule", ("used_by",)), "asset", HOST))
        return pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])

    async def scenarios(*_a: Any, **_k: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def scores(*_a: Any, **_k: Any) -> Any:
        return (7.8, 0.5, True), gate.LOOKUP_READ

    async def software(*_a: Any, **_k: Any) -> Any:
        return (), gate.LOOKUP_READ

    async def fixes(*_a: Any, **_k: Any) -> Any:
        return ((), "none", ()), gate.LOOKUP_READ

    async def paused(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)
    monkeypatch.setattr(store, "_profile", profile)
    monkeypatch.setattr(store, "_primary_assets", index)
    monkeypatch.setattr(store, "_scenarios_for", scenarios)
    monkeypatch.setattr(store, "default_scenario_reader", nothing)
    monkeypatch.setattr(store, "_drop_inventory_held", nothing)
    monkeypatch.setattr(ctem_cve_software, "cve_scores", scores)
    monkeypatch.setattr(ctem_cve_software, "cve_software", software)
    monkeypatch.setattr(ctem_cve_software, "cve_fixes", fixes)
    monkeypatch.setattr(opening_pause, "is_on", paused)


async def _case(session: Any) -> CtemCase:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    case = CtemCase(
        organization_id=org.id,
        title="Patch",
        remediation_kind="patch",
        keys=[f"patch:vulnerability/{CVE.lower()}"],
        state="new",
    )
    session.add(case)
    await session.flush()
    return case


async def _write(session: Any, case: CtemCase, *, at: datetime = NOW, **fields: Any) -> dict[str, Any]:
    """One ``side_findings`` item written by an agent's tool; the outcome the write answers."""
    item = {
        "subject": HOST,
        "subject_kind": "asset",
        "trigger_path": "new_vulnerability",
        "cves": [CVE],
        "evidence": {"summary": "exposed", "kev": True, "cvss": 7.8, "software": ["windows server"]},
    }
    (finding,) = side.parse([{**item, **fields}])
    report: list[dict[str, Any]] = []
    await side_finding_record.record(session, case, finding, actor="agent", now=at, recorded_via="tool", report=report)
    await session.flush()
    return report[0]


async def _signals(session: Any) -> list[CtemSignal]:
    return list((await session.execute(select(CtemSignal).execution_options(populate_existing=True))).scalars())


async def test_a_finding_held_for_its_version_is_decided_again_on_the_same_signal() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _case(session)
        held = await _write(session, case, fixed_version="10.0.20348.2322")
        assert (held["state"], held["reason_code"]) == ("to_validate", "version_not_verified")
        assert held["reason"] and held["next"] == side.ADD_VERSION_NOTE and held["cves"] == [CVE]

        read = await _write(session, case, at=NOW + timedelta(hours=1), running_version="10.0.20348.2000")
        (row,) = await _signals(session)
        assert read["signal"] == held["signal"] and row.seen_count == 2
        assert read["state"] == row.state == "confirmed" and "reason_code" not in read
        assert row.evidence["running_version"] == "10.0.20348.2000"
        assert row.evidence["fixed_version"] == "10.0.20348.2322"


@pytest.mark.parametrize(
    "fields",
    [{"running_version": "unknown"}, {"version_basis": "not read"}, {"version_basis": "inferred"}],
)
async def test_a_placeholder_or_an_inferred_version_is_held(fields: dict[str, Any]) -> None:
    async with _database() as sessions, sessions() as session:
        held = await _write(session, await _case(session), fixed_version="10.0.20348.2322", **fields)
        assert (held["state"], held["reason_code"]) == ("to_validate", "version_not_verified")


async def test_a_re_sighting_that_joins_a_case_answers_the_case(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions, sessions() as session:
        case = await _case(session)
        await _write(session, case)

        async def on(*_a: Any, **_k: Any) -> bool:
            return True

        async def join(_db: Any, row: Any, **_k: Any) -> None:
            row.case_id, row.state = case.id, "case_opened"

        monkeypatch.setattr(opening_pause, "is_on", on)
        monkeypatch.setattr(case_open, "open_from_signal", join)
        joined = await _write(session, case, at=NOW + timedelta(hours=1), running_version="10.0.20348.2000")
        assert joined["state"] == "case_opened" and joined["case_id"] == str(case.id)
        assert "reason_code" not in joined and "next" not in joined


async def test_a_case_the_database_refuses_leaves_the_signal_confirmed_and_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rolled back savepoint expires the row: it is read again, so the write still answers its state."""

    async def on(*_a: Any, **_k: Any) -> bool:
        return True

    async def refused(db: Any, row: Any, **_k: Any) -> None:
        row.state = "no such state"
        await db.flush()

    monkeypatch.setattr(opening_pause, "is_on", on)
    monkeypatch.setattr(case_open, "open_from_signal", refused)
    async with _database() as sessions, sessions() as session:
        answer = await _write(session, await _case(session), running_version="10.0.20348.2000")
        assert answer["recorded"] is True and answer["state"] == "confirmed"


async def test_a_gate_that_could_not_run_answers_new(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("no profile")

    monkeypatch.setattr(store, "_profile", broken)
    async with _database() as sessions, sessions() as session:
        answer = await _write(session, await _case(session), running_version="10.0.20348.2000")
        assert answer["recorded"] is True and answer["state"] == "new"
        assert answer["gate_note"] == side.NOT_DECIDED_NOTE and "reason_code" not in answer
