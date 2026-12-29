# SPDX-License-Identifier: Apache-2.0

"""#6328 on PostgreSQL: the boot repair moves out of an upgrade case the members that do not run its product.

The production case: a Windows cumulative-update case (``upgrade:microsoft/windows@latest``) listed a
source-code repository, reached by a one-word ``name`` hop (``cc`` inside ``siemens desigo_cc 10.0``) of a
``relationship:has`` delivery for a KEV CVE also linked to Windows, from an un-inventoried SKU. The repair
moves that member out (row and member history gone, signal released to the scope gate, one note on the
case), keeps the Windows workstation, logs the counts, and a second run changes nothing. Doubt keeps:
a case every member of which would leave stays whole, a case whose running assets cannot be read too.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.assets import case_versions as ctem_case_versions
from app.services.ctem.repairs import upgrade_member_repair as repair
from app.services.ctem.scoping import case_join
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
CVE = "CVE-2026-1001"
WINDOWS_KEY = "upgrade:microsoft/windows@latest"
REPO = "acme/plc-cc-tools"
WORKSTATION = "WS-001"
NAME_HOP = {
    "asset": REPO,
    "software": "cc",
    "reference": "siemens desigo_cc 10.0",
    "match": "name",
    "version_verified": False,
    "source": "opencrq",
}


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemupgrademember", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture
def running(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    names = [WORKSTATION]

    async def fake(_db: Any, _case: Any) -> list[str]:
        return list(names)

    monkeypatch.setattr(ctem_case_versions, "running_asset_names", fake)
    return names


def _signal(org: uuid.UUID, n: int, decision: dict[str, Any]) -> CtemSignal:
    seen = NOW - timedelta(days=n)
    return CtemSignal(
        id=uuid.uuid4(),
        organization_id=org,
        trigger_path="new_vulnerability",
        lens="inside",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref=CVE,
        dedupe_key=f"new_vulnerability:opencti:{CVE}|{n}-{uuid.uuid4().hex[:6]}",
        evidence={"cve": CVE, "kev": True, "stix_type": "relationship:has"},
        state="case_opened",
        decision=decision,
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=seen,
        last_seen_at=seen,
        observed_at=seen,
        seen_count=1,
    )


def _repository_signal(org: uuid.UUID, n: int = 2) -> CtemSignal:
    # Joined before #6329: the name hop was then read as proven.
    return _signal(org, n, {"outcome": "case", "reconcile": {"assets": [], "primary_assets": [dict(NAME_HOP)]}})


def _workstation_signal(org: uuid.UUID, n: int = 1) -> CtemSignal:
    return _signal(org, n, {"outcome": "case", "reconcile": {"assets": [WORKSTATION]}})


async def _case(session: Any, org_id: uuid.UUID, signals: list[CtemSignal]) -> CtemCase:
    case = CtemCase(
        organization_id=org_id,
        title="Upgrade Microsoft Windows",
        remediation_kind="upgrade",
        product_label="Microsoft Windows",
        keys=[WINDOWS_KEY],
        state="analyzing",
    )
    session.add(case)
    await session.flush()
    for s in signals:
        s.case_id = case.id
        session.add(s)
        await session.flush()
        session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(s.id), open=True))
        session.add(
            CtemCaseEvent(case_id=case.id, actor="system", kind="signal", at=s.first_seen_at, issue=f"signal:{s.id}")
        )
    await session.flush()
    return case


async def _org(session: Any) -> Organization:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org


def test_the_name_hop_is_read_by_the_repair_only() -> None:
    org = uuid.uuid4()
    signal = _repository_signal(org)
    assert case_join.signal_member_assets(signal) == []
    assert case_join.reached_assets(signal) == [REPO]
    assert case_join.runs_none_of(signal, [WORKSTATION]) is False, "the join never refuses on a name hop alone"
    assert case_join.runs_none_of(signal, [WORKSTATION], reached=True) is True
    assert case_join.runs_none_of(_workstation_signal(org), ["ws-001"], reached=True) is False
    assert case_join.runs_none_of(signal, [], reached=True) is False, "no running asset read: doubt keeps"


async def test_the_repository_leaves_the_windows_case_once(running: list[str]) -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            repo, ws = _repository_signal(org.id), _workstation_signal(org.id)
            case = await _case(session, org.id, [repo, ws])
            case.pinned_issues = [f"signal:{repo.id}"]
            await session.commit()
            org_id, case_id, repo_id, ws_id = org.id, case.id, repo.id, ws.id
        async with sessions() as session:
            dry = await repair.move_out_non_running_members(session, org_id, now=NOW)
            await session.commit()
        assert (dry["cases"], dry["members_moved"], dry["members_before"], dry["members_after"]) == (1, 1, 2, 1)
        assert dry["released"] == [repo_id]
        async with sessions() as session:
            members = await session.scalar(select(func.count(CtemCaseIssue.id)).where(CtemCaseIssue.case_id == case_id))
            assert members == 2, "the dry run writes nothing"
            done = await repair.move_out_non_running_members(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert (done["members_before"], done["members_after"], done["members_moved"]) == (2, 1, 1)
        async with sessions() as session:
            members = list(
                (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id))).scalars()
            )
            assert [m.external_id for m in members] == [str(ws_id)]
            history = list(
                (
                    await session.execute(
                        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id).order_by(CtemCaseEvent.at)
                    )
                ).scalars()
            )
            assert [e.issue for e in history if e.kind == "signal"] == [f"signal:{ws_id}"]
            notes = [e for e in history if e.kind == "note"]
            assert len(notes) == 1 and notes[0].evidence == f"signal:{repo_id}"
            assert "Microsoft Windows" in str(notes[0].reason)
            moved = await session.get(CtemSignal, repo_id)
            assert moved is not None and moved.case_id is None and moved.state == "new" and moved.decision is None
            kept = await session.get(CtemSignal, ws_id)
            assert kept is not None and kept.case_id == case_id
            stored = await session.get(CtemCase, case_id)
            assert stored is not None and stored.pinned_issues == []
        async with sessions() as session:
            again = await repair.move_out_non_running_members(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert (again["cases"], again["members_moved"]) == (0, 0)


async def test_doubt_keeps_the_members(running: list[str]) -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            alone = await _case(session, org.id, [_repository_signal(org.id)])
            await session.commit()
            org_id, alone_id = org.id, alone.id
        async with sessions() as session:
            whole = await repair.move_out_non_running_members(session, org_id, dry_run=False, now=NOW)
            await session.commit()
        assert (whole["cases"], whole["members_moved"], whole["cases_kept_whole"]) == (0, 0, 1)
        running.clear()
        async with sessions() as session:
            unread = await repair.move_out_non_running_members(session, org_id, dry_run=False, now=NOW)
            await session.commit()
            members = await session.scalar(
                select(func.count(CtemCaseIssue.id)).where(CtemCaseIssue.case_id == alone_id)
            )
        assert (unread["members_moved"], unread["cases_kept_whole"], members) == (0, 0, 1)
