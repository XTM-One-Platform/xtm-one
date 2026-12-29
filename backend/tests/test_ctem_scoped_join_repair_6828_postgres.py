# SPDX-License-Identifier: Apache-2.0

"""#6828 on PostgreSQL: the boot repair moves out of a case the findings the scoped join put there with another fix.

The case of the report: a control case on one setting held the possible duplicates and the other coverage findings of
every device of its primary asset, rated P1 for some, and no reconciliation case was ever opened. The repair sends
each to the case of its own fix, puts the urgency they raised back, keeps what a person did, and a second pass moves
nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.cases import case_severity
from app.services.ctem.cases import case_title_count as title_count
from app.services.ctem.repairs import scoped_join_repair as repair
from app.services.ctem.scoping import coverage_causes
from app.services.ctem.scoping import scoped_join as scoped
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
OPENED = NOW - timedelta(days=10)
CONTROL_KEY = "restore_control:control/edr-tamper-protection"
RECONCILE_KEY = coverage_causes.coverage_cause_key("xtm_one", "merge_candidate")
SOMEONE = "9f0c1a52-6a3e-4a0f-8a43-0d2c55a0b111"


@pytest.fixture
async def sessions(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from app.services.ctem.cases import case_owner as ctem_case_owner
    from app.services.ctem.cases import opening_budget
    from app.services.ctem.scoping import opening_pause

    async def no_owner(_db: Any, _signal: Any, _case: Any = None) -> ctem_case_owner.Route:
        return ctem_case_owner.Route()

    async def yes(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(ctem_case_owner, "route_for_signal", no_owner)
    monkeypatch.setattr(opening_pause, "is_on", yes)
    monkeypatch.setattr(opening_budget, "take_opening_token", yes)
    async with scratch_database("ctemscopedjoinrepair6828", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _signal(path: str, host: str, evidence: dict[str, Any], *, severity: str = "P3", hours: int = 720) -> CtemSignal:
    return CtemSignal(
        id=uuid.uuid4(),
        trigger_path=path,
        lens="inside",
        source_provider="xtm_one",
        subject_kind="asset",
        subject_ref=host,
        subject_label=host,
        dedupe_key=f"{path}:{host}:{uuid.uuid4().hex[:8]}",
        evidence=evidence,
        state="case_opened",
        decision={"outcome": "case", "state": "confirmed", "severity": severity, "sla_hours": hours},
        recorded_via="listener",
        recorded_by="system",
    )


def _own(host: str) -> CtemSignal:
    return _signal("control_decay", host, {"state": "regressed", "control": "EDR tamper protection"})


def _duplicate(host: str, **urgency: Any) -> CtemSignal:
    return _signal("blind_spot", host, {"event": coverage_causes.SENSOR_COVERAGE_EVENT, "detail": "merge_candidate"}, **urgency)


def _unnamed(host: str) -> CtemSignal:
    return _signal("blind_spot", host, {"state": "agent_silent"})


async def _org(db: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    db.add(org)
    await db.flush()
    return org.id


async def _case(db: AsyncSession, org_id: uuid.UUID, **values: Any) -> CtemCase:
    held: dict[str, Any] = {
        "title": "Restore EDR tamper protection",
        "remediation_kind": "restore_control",
        "keys": [CONTROL_KEY],
        "pinned_issues": [],
        "state": "analyzing",
        "trigger_path": "control_decay",
        "created_at": OPENED,
    }
    case = CtemCase(id=uuid.uuid4(), organization_id=org_id, vertical="cyber", **{**held, **values})
    db.add(case)
    await db.flush()
    return case


async def _hold(
    db: AsyncSession, case: CtemCase, signal: CtemSignal, *, at: datetime, joined: bool = False, open_: bool = True
) -> str:
    """Put *signal* on *case* as a join at *at* did, its urgency included; *joined*: by the scoped join. The member id."""
    signal.organization_id = case.organization_id
    signal.case_id = case.id
    if joined:
        params = {"case_id": str(case.id), "case_key": case.keys[0], "via": "primary_asset", "name": "endpoints"}
        record = {"reason_code": scoped.JOINED_SCOPED_CASE_CODE, "reason": "joined", "reason_params": params}
        signal.decision = {**(signal.decision or {}), "joined_case": record}
    db.add(signal)
    await db.flush()
    db.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=open_))
    db.add(CtemCaseEvent(case_id=case.id, actor="system", kind="signal", at=at, issue=f"signal:{signal.id}"))
    severity, hours, _ = case_severity.severity_of(signal.decision)
    if case.severity is None or case_severity.severity_rank(severity) < case_severity.severity_rank(case.severity):
        case.severity = severity
    due = at + timedelta(hours=hours or 0)
    case.sla_due_at = due if case.sla_due_at is None else min(case.sla_due_at, due)
    await db.flush()
    return f"signal:{signal.id}"


async def _members(db: AsyncSession, case_id: uuid.UUID) -> set[str]:
    rows = await db.scalars(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id))
    return {f"{r.source}:{r.external_id}" for r in rows}


async def _notes(db: AsyncSession, case_id: uuid.UUID) -> list[CtemCaseEvent]:
    query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "note")
    return list(await db.scalars(query))


def _named(note: CtemCaseEvent) -> set[str]:
    return set(str(note.evidence).split(", "))


async def _with_key(db: AsyncSession, key: str) -> list[CtemCase]:
    return [c for c in await db.scalars(select(CtemCase)) if key in c.keys]


async def test_the_findings_of_another_fix_leave_for_their_own_case_once(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as db:
        org_id = await _org(db)
        case = await _case(db, org_id)
        case_id = case.id
        own = await _hold(db, case, _own("mac-1"), at=OPENED)
        unnamed = await _hold(db, case, _unnamed("mac-2"), at=OPENED + timedelta(days=1), joined=True)
        kept_due = case.sla_due_at
        urgent = _duplicate("pc-1", severity="P1", hours=24)
        moved = [
            await _hold(db, case, urgent, at=OPENED + timedelta(days=2), joined=True),
            await _hold(db, case, _duplicate("pc-2"), at=OPENED + timedelta(days=3), joined=True),
        ]
        encryption = _signal("control_decay", "pc-3", {"state": "regressed", "control": "Disk encryption"})
        other = await _hold(db, case, encryption, at=OPENED + timedelta(days=4), joined=True)
        assert case.severity == "P1" and case.sla_due_at == OPENED + timedelta(days=3)
        case.sla_breached_at = OPENED + timedelta(days=3, minutes=5)
        case.due_at = OPENED + timedelta(days=5)
        await db.commit()

    dry = await repair.repair_organization(org_id, sessions=sessions, now=NOW)
    assert (dry["cases"], dry["moved"]) == (1, 3)
    async with sessions() as db:
        assert await _members(db, case_id) == {own, unnamed, *moved, other}, "the dry run writes nothing"

    done = await repair.repair_organization(org_id, sessions=sessions, dry_run=False, now=NOW)
    assert (done["cases"], done["moved"], done["put_back"], done["waiting"]) == (1, 3, 1, 0)
    async with sessions() as db:
        assert await _members(db, case_id) == {own, unnamed}
        [reconcile] = await _with_key(db, RECONCILE_KEY)
        assert await _members(db, reconcile.id) == set(moved) and reconcile.severity == "P1"
        [encrypt] = await _with_key(db, "restore_control:control/disk encryption")
        assert await _members(db, encrypt.id) == {other}
        for member in (*moved, other):
            signal = await db.get(CtemSignal, uuid.UUID(member.partition(":")[2]))
            assert signal is not None and signal.state == "case_opened" and "joined_case" not in (signal.decision or {})

        stored = await db.get(CtemCase, case_id)
        assert stored is not None
        assert (stored.severity, stored.sla_due_at, stored.sla_breached_at) == ("P3", kept_due, None)
        assert stored.due_at == OPENED + timedelta(days=5), "the due date is a person's"
        notes = await _notes(db, case_id)
        assert len(notes) == 3
        [out] = [n for n in notes if RECONCILE_KEY in str(n.reason)]
        assert str(reconcile.id) in str(out.reason) and _named(out) == set(moved)
        [out_other] = [n for n in notes if str(encrypt.id) in str(n.reason)]
        assert _named(out_other) == {other}
        assert any("priority P1 -> P3" in str(n.reason) for n in notes)
        [came] = await _notes(db, reconcile.id)
        assert str(case_id) in str(came.reason) and _named(came) == set(moved)
        history = await db.scalars(
            select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "signal")
        )
        assert len(list(history)) == 5, "the history of the case stays as it was"

    again = await repair.repair_organization(org_id, sessions=sessions, dry_run=False, now=NOW)
    assert not any(again.values())


async def test_what_a_person_did_stays(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as db:
        org_id = await _org(db)
        case = await _case(db, org_id)
        await _hold(db, case, _own("mac-1"), at=OPENED)
        at = OPENED + timedelta(days=1)
        pinned = await _hold(db, case, _duplicate("pc-1"), at=at, joined=True)
        case.pinned_issues = [pinned]
        touched = await _hold(db, case, _duplicate("pc-2"), at=at, joined=True)
        db.add(CtemCaseEvent(case_id=case.id, actor=SOMEONE, kind="issue_reopened", at=NOW, issue=touched))
        await _hold(db, case, _duplicate("pc-3"), at=at)  # no record of the join: someone put it there
        await _hold(db, case, _duplicate("pc-4"), at=at, joined=True, open_=False)
        elsewhere = await _case(db, org_id)
        carried = _duplicate("pc-5")
        await _hold(db, elsewhere, carried, at=at, joined=True)
        await _hold(db, elsewhere, _own("mac-2"), at=OPENED)
        decision: dict[str, Any] = carried.decision or {}
        record = dict(decision["joined_case"])
        carried.decision = {
            **decision,
            "joined_case": {**record, "reason_params": {**record["reason_params"], "case_id": str(case.id)}},
        }
        merged = await _case(db, org_id, keys=[CONTROL_KEY, RECONCILE_KEY])
        await _hold(db, merged, _own("mac-3"), at=OPENED)
        await _hold(db, merged, _duplicate("pc-6"), at=at, joined=True)
        await db.commit()
    done = await repair.repair_organization(org_id, sessions=sessions, dry_run=False, now=NOW)
    assert not any(done.values())


async def test_an_urgency_another_rule_gave_stays(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as db:
        org_id = await _org(db)
        case = await _case(db, org_id)
        case_id = case.id
        await _hold(db, case, _own("mac-1"), at=OPENED)
        await _hold(db, case, _duplicate("pc-1", severity="P1", hours=24), at=OPENED + timedelta(days=1), joined=True)
        db.add(
            CtemCaseEvent(case_id=case_id, actor="system", kind="note", at=NOW, reason="Priority P2 -> P1: ports open")
        )
        earlier = OPENED + timedelta(hours=1)
        case.sla_due_at = earlier
        await db.commit()
    done = await repair.repair_organization(org_id, sessions=sessions, dry_run=False, now=NOW)
    assert (done["moved"], done["put_back"]) == (1, 0)
    async with sessions() as db:
        stored = await db.get(CtemCase, case_id)
        assert stored is not None and (stored.severity, stored.sla_due_at) == ("P1", earlier)


async def test_a_case_that_also_holds_a_source_issue_keeps_its_urgency(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as db:
        org_id = await _org(db)
        case = await _case(db, org_id)
        case_id = case.id
        await _hold(db, case, _own("mac-1"), at=OPENED)
        await _hold(db, case, _duplicate("pc-1", severity="P1", hours=24), at=OPENED + timedelta(days=1), joined=True)
        db.add(CtemCaseIssue(case_id=case_id, source="openaev", external_id="finding-1", open=True))
        await db.commit()
    done = await repair.repair_organization(org_id, sessions=sessions, dry_run=False, now=NOW)
    assert (done["moved"], done["put_back"]) == (1, 0)
    async with sessions() as db:
        stored = await db.get(CtemCase, case_id)
        assert stored is not None and stored.severity == "P1"


async def test_a_case_that_fails_is_left_as_it_was_and_the_next_one_is_repaired(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with sessions() as db:
        org_id = await _org(db)
        held: dict[uuid.UUID, set[str]] = {}
        for host in ("1", "2"):
            case = await _case(db, org_id, keys=[f"{CONTROL_KEY}-{host}"])
            await _hold(db, case, _own(f"mac-{host}"), at=OPENED)
            await _hold(db, case, _duplicate(f"pc-{host}"), at=OPENED, joined=True)
            held[case.id] = await _members(db, case.id)
        await db.commit()
    broken = min(held, key=str)
    follow = title_count.follow_devices

    async def fails(db: AsyncSession, case: Any, **kw: Any) -> bool:
        if case.id == broken:
            raise RuntimeError("no answer")
        return await follow(db, case, **kw)

    monkeypatch.setattr(title_count, "follow_devices", fails)
    done = await repair.repair_organization(org_id, sessions=sessions, dry_run=False, now=NOW)
    assert (done["failed"], done["moved"]) == (1, 1)
    async with sessions() as db:
        left = {case_id: await _members(db, case_id) for case_id in held}
        assert left[broken] == held[broken]
        assert sorted(len(m) for m in left.values()) == [1, 2]


@pytest.mark.parametrize(
    ("closed", "moves"),
    [
        ({"state": "resolved", "resolution_kind": "fixed"}, True),
        ({"state": "mitigated_watching"}, True),
        ({"state": "resolved", "resolution_kind": "closed_by_decision"}, False),
        ({"state": "resolved", "resolution_kind": "dismissed"}, False),
        ({"state": "accepted_risk", "accepted_reason": "kept until the hardware is replaced"}, False),
    ],
    ids=["fixed", "watched", "decided", "dismissed", "accepted"],
)
async def test_a_closed_case_gives_its_open_findings_back_only_when_its_fix_was_proven(
    sessions: async_sessionmaker[AsyncSession], closed: dict[str, Any], moves: bool
) -> None:
    async with sessions() as db:
        org_id = await _org(db)
        if closed["state"] == "accepted_risk":
            from app.models.user import User

            owner = User(id=uuid.uuid4(), email="owner@test.local", full_name="Owner", hashed_password="x")
            db.add(owner)
            await db.flush()
            closed = {**closed, "owner_user_id": owner.id}
        case = await _case(db, org_id, **closed)
        case_id = case.id
        await _hold(db, case, _own("mac-1"), at=OPENED, open_=False)
        member = await _hold(db, case, _duplicate("pc-1", severity="P1", hours=24), at=OPENED, joined=True)
        await db.commit()
    done = await repair.repair_organization(org_id, sessions=sessions, dry_run=False, now=NOW)
    assert (done["moved"], done["put_back"]) == (int(moves), 0)
    async with sessions() as db:
        assert (member in await _members(db, case_id)) is not moves
        assert len(await _with_key(db, RECONCILE_KEY)) == int(moves)
        stored = await db.get(CtemCase, case_id)
        assert stored is not None and (stored.state, stored.severity) == (closed["state"], "P1")


async def test_an_open_case_is_never_emptied(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as db:
        org_id = await _org(db)
        case = await _case(db, org_id)
        await _hold(db, case, _own("mac-1"), at=OPENED, open_=False)
        await _hold(db, case, _duplicate("pc-1"), at=OPENED, joined=True)
        await db.commit()
    done = await repair.repair_organization(org_id, sessions=sessions, dry_run=False, now=NOW)
    assert (done["moved"], done["kept_whole"]) == (0, 1)


async def test_a_finding_whose_case_cannot_open_waits_on_the_case_it_is_on(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.cases import opening_budget

    async with sessions() as db:
        org_id = await _org(db)
        case = await _case(db, org_id)
        case_id = case.id
        await _hold(db, case, _own("mac-1"), at=OPENED)
        at = OPENED + timedelta(days=1)
        members = {
            await _hold(db, case, _duplicate("pc-1", severity="P1", hours=24), at=at, joined=True),
            await _hold(db, case, _duplicate("pc-2"), at=at, joined=True),
        }
        await db.commit()

    async def spent(_vertical: str) -> bool:
        return False

    async def left(_vertical: str) -> bool:
        return True

    monkeypatch.setattr(opening_budget, "take_opening_token", spent)
    done = await repair.repair_organization(org_id, sessions=sessions, dry_run=False, now=NOW)
    assert (done["moved"], done["waiting"]) == (0, 2)
    async with sessions() as db:
        assert members <= await _members(db, case_id)
        assert not await _notes(db, case_id)
        stored = await db.get(CtemCase, case_id)
        assert stored is not None and stored.severity == "P1"
    monkeypatch.setattr(opening_budget, "take_opening_token", left)
    done = await repair.repair_organization(org_id, sessions=sessions, dry_run=False, now=NOW)
    assert (done["moved"], done["waiting"], done["put_back"]) == (2, 0, 1)


async def test_the_boot_repair_runs_once(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import database
    from app.services.ctem.repairs import upgrade_repairs as ctem_upgrade_repairs

    done: list[bool] = []

    async def is_done() -> bool:
        return bool(done)

    async def mark() -> None:
        done.append(True)

    monkeypatch.setattr(database, "maintenance_session", sessions)
    monkeypatch.setattr(repair, "_upgrade_done", is_done)
    monkeypatch.setattr(repair, "_mark_upgrade_done", mark)
    async with sessions() as db:
        case = await _case(db, await _org(db))
        await _hold(db, case, _own("mac-1"), at=OPENED)
        await _hold(db, case, _duplicate("pc-1"), at=OPENED, joined=True)
        await db.commit()
    assert (await repair.run_upgrade_repair())["moved"] == 1
    assert done == [True]
    assert not any((await repair.run_upgrade_repair()).values())
    assert "ctem-scoped-join-repair" in [name for name, _ in ctem_upgrade_repairs._repairs()]
