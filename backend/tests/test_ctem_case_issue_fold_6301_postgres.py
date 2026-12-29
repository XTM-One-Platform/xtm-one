# SPDX-License-Identifier: Apache-2.0

"""#6301 on PostgreSQL: one case issue per CVE x asset, at the join and in the boot repair.

The production case: one CVE, many signals (one per vendor SKU) on the same assets, each a member
row and an "A signal joined the case" history row. A further signal with the identity (source, CVEs,
assets) of an open member folds into it as a sighting; a signal on another asset or another CVE still
joins as its own member. The repair folds the stored duplicates into the oldest member, removes their
history rows, counts the joins on the kept row, keeps the signals linked, and a second run changes
nothing.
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
from app.services.ctem.cases import case_issue_fold as fold
from app.services.ctem.cases import case_open
from app.services.ctem.scoping import advisory_members, case_join
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
CVE = "CVE-2026-145705"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemcaseissuefold", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _signal(org: uuid.UUID, n: int, *, cve: str = CVE, asset: str = "ipc-01", **kw: Any) -> CtemSignal:
    seen = NOW - timedelta(days=n)
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organization_id": org,
        "trigger_path": "new_vulnerability",
        "lens": "inside",
        "source_provider": "opencti",
        "subject_kind": "vulnerability",
        "subject_ref": cve,
        "dedupe_key": f"new_vulnerability:opencti:{cve}|sku{n}-{uuid.uuid4().hex[:6]}",
        "evidence": {"software": [f"siemens simatic_ipc_model{n}"], "stix_type": "relationship:has"},
        "state": "confirmed",
        "decision": {"outcome": "case", "reconcile": {"assets": [asset]}},
        "recorded_via": "listener",
        "recorded_by": "system",
        "first_seen_at": seen,
        "last_seen_at": seen,
        "observed_at": seen,
        "seen_count": 1,
    }
    values.update(kw)
    return CtemSignal(**values)


def test_the_identity_is_the_source_the_cves_and_the_assets() -> None:
    org = uuid.uuid4()
    a, b = _signal(org, 1), _signal(org, 2, asset="IPC-01")
    assert advisory_members.member_identity(a) == advisory_members.member_identity(b) == ("opencti", (CVE,), ("ipc-01",))
    assert advisory_members.member_identity(_signal(org, 3, asset="ipc-02")) != advisory_members.member_identity(a)
    assert advisory_members.member_identity(_signal(org, 4, cve="CVE-2026-1")) != advisory_members.member_identity(a)
    assert advisory_members.member_identity(_signal(org, 5, cve="no cve", subject_ref="indicator--x")) is None


async def _case_with_members(session: Any, org_id: uuid.UUID, signals: list[CtemSignal]) -> CtemCase:
    case = CtemCase(organization_id=org_id, title="Upgrade", remediation_kind="upgrade", keys=["k"], state="new")
    session.add(case)
    await session.flush()
    for s in signals:
        s.case_id, s.state = case.id, "case_opened"
        session.add(s)
        await session.flush()
        session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(s.id), open=True))
        session.add(
            CtemCaseEvent(case_id=case.id, actor="system", kind="signal", at=s.first_seen_at, issue=f"signal:{s.id}")
        )
    await session.flush()
    return case


async def _count(session: Any, model: Any, case_id: uuid.UUID, **where: Any) -> int:
    query = select(func.count(model.id)).where(model.case_id == case_id)
    for name, value in where.items():
        query = query.where(getattr(model, name) == value)
    return int(await session.scalar(query) or 0)


async def test_a_signal_with_the_identity_of_an_open_member_folds_into_it_at_the_join(monkeypatch: Any) -> None:
    async def opening_on(*_a: Any, **_k: Any) -> bool:
        return True

    from app.services.ctem.scoping import opening_pause

    monkeypatch.setattr(opening_pause, "is_on", opening_on)

    async def no_flag(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(case_join, "flag_decisions_on_join", no_flag)
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            first = _signal(org.id, 5)
            case = await _case_with_members(session, org.id, [first])
            same = _signal(org.id, 1)
            other_asset = _signal(org.id, 2, asset="ipc-02")
            session.add_all([same, other_asset])
            await session.flush()
            assert await case_open.join_case(session, same, case, now=NOW)
            assert await case_open.join_case(session, other_asset, case, now=NOW)
            await session.commit()
            case_id, first_id, same_id = case.id, first.id, same.id
        async with sessions() as session:
            assert await _count(session, CtemCaseIssue, case_id) == 2, "one issue per CVE x asset"
            assert await _count(session, CtemCaseEvent, case_id, kind="signal") == 2
            kept = await session.get(CtemSignal, first_id)
            joined = await session.get(CtemSignal, same_id)
        assert kept is not None and kept.seen_count == 2 and kept.last_seen_at == NOW - timedelta(days=1)
        assert len(kept.evidence["software"]) == 2
        assert joined is not None and joined.case_id == case_id and joined.state == "case_opened"
        assert joined.decision[advisory_members.FOLDED_INTO] == f"signal:{first_id}"


async def test_the_repair_folds_stored_duplicates_once_and_counts_the_joins() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            dupes = [_signal(org.id, n) for n in range(6)]
            apart = _signal(org.id, 10, asset="ipc-02")
            case = await _case_with_members(session, org.id, [*dupes, apart])
            oldest = dupes[-1]
            case.pinned_issues = [f"signal:{dupes[0].id}"]
            session.add(
                CtemCaseEvent(
                    case_id=case.id, actor="system", kind="issue_closed", at=NOW, issue=f"signal:{dupes[1].id}"
                )
            )
            # #6729: the case held the kept signal before it joined; that event is not its join row.
            session.add(
                CtemCaseEvent(
                    case_id=case.id,
                    actor="system",
                    kind="signal",
                    at=NOW - timedelta(days=30),
                    issue=f"signal:{oldest.id}",
                    to_value="held_closed",
                    reason="held",
                )
            )
            await session.commit()
            org_id, case_id, oldest_id = org.id, case.id, oldest.id
        async with sessions() as session:
            dry = await fold.repair_duplicate_members(session, org_id)
            await session.commit()
        assert (dry["cases"], dry["members_removed"], dry["events_removed"]) == (1, 5, 6)
        assert (dry["members_before"], dry["members_after"]) == (7, 2)
        async with sessions() as session:
            assert await _count(session, CtemCaseIssue, case_id) == 7, "the dry run writes nothing"
            done = await fold.repair_duplicate_members(session, org_id, dry_run=False)
            await session.commit()
        assert (done["members_after"], done["signal_events_before"], done["signal_events_after"]) == (2, 8, 3)
        async with sessions() as session:
            members = list(
                (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id))).scalars()
            )
            assert {m.external_id for m in members} == {str(oldest_id), str(apart.id)}
            rows = (
                await session.execute(
                    select(CtemCaseEvent.to_value, CtemCaseEvent.reason).where(
                        CtemCaseEvent.case_id == case_id, CtemCaseEvent.issue == f"signal:{oldest_id}"
                    )
                )
            ).all()
            assert {tuple(row) for row in rows} == {("held_closed", "held"), (None, "6 signals joined (#6301)")}
            assert await _count(session, CtemCaseEvent, case_id, kind="issue_closed") == 0
            linked = await session.scalar(select(func.count(CtemSignal.id)).where(CtemSignal.case_id == case_id))
            assert linked == 7, "the member signals stay linked to the case"
            stored = await session.get(CtemCase, case_id)
            assert stored is not None and stored.pinned_issues == [f"signal:{oldest_id}"]
        async with sessions() as session:
            again = await fold.repair_duplicate_members(session, org_id, dry_run=False)
            await session.commit()
        assert (again["cases"], again["members_removed"], again["events_removed"]) == (0, 0, 0)
