# SPDX-License-Identifier: Apache-2.0

"""#6543: a device failing two controls is a member of both controls' cases.

The member signal of a control reading was keyed on the device alone, so the second control's sighting
landed on the first control's signal: it stayed on the first case, its evidence was overwritten with the
second control's, and the second case counted the device as recorded and never tried it again. Now the
control is part of the key, a device is a member only when its signal is on the case, and a row stored
under the old key is met only by its own control. On PostgreSQL, through the sweep's own member step.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.cases import control_members, signal_admission, signal_record, source_control_reads
from app.services.ctem.scoping import case_fix, case_join, control_signals, opening_pause
from app.services.ctem.signals import signals
from app.services.ctem.signals.case_link import SIGNAL_SOURCE
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
HEALTH = "restore_control:control/sensor-health-nosensordata"
SCID = "restore_control:control/scid-5091"
DEVICE = "mac-x.corp"
OLD_KEY = f"control_decay:asset:{DEVICE}"


def _member(key: str, **evidence: Any) -> side.SideFinding:
    named = source_control_reads.member_evidence(key)
    assert named is not None
    return side.SideFinding(
        DEVICE, "asset", "control_decay", control_members.CONTROL_MEMBER_SOURCE, {**named, **evidence}
    )


# --- The key ---------------------------------------------------------------------------


def test_the_control_is_part_of_a_member_signal_key() -> None:
    health = side.signal_input(_member(HEALTH), case_id=None)
    scid = side.signal_input(_member(SCID), case_id=None)
    assert health.dedupe_key == f"{OLD_KEY}:control/sensor-health-nosensordata"
    assert scid.dedupe_key == f"{OLD_KEY}:control/scid-5091"
    assert health.legacy_dedupe_key == scid.legacy_dedupe_key == OLD_KEY
    # The key survives the intake's own normalisation, and a title or a CVE never hides the control.
    assert signals.normalize(scid).dedupe_key == scid.dedupe_key
    for extra in ({"title": "Same title"}, {"cves": ["CVE-2026-1234"]}, {"technique": "T1562.001"}):
        keys = {side.signal_input(_member(key, **extra), case_id=None).dedupe_key for key in (HEALTH, SCID)}
        assert keys == {health.dedupe_key, scid.dedupe_key}


def test_no_other_signal_changes_key() -> None:
    evidence = {"check_id": "scid-5091", "summary": "not compliant"}
    claim = side.signal_input(side.SideFinding(DEVICE, "asset", "control_decay", evidence=evidence), case_id=None)
    assert claim.dedupe_key == OLD_KEY and claim.legacy_dedupe_key is None
    exposure = {**evidence, signals.CONTROL_MEMBER_EVIDENCE: True}
    other = side.signal_input(side.SideFinding(DEVICE, "asset", "new_exposure", evidence=exposure), case_id=None)
    assert other.dedupe_key == f"new_exposure:asset:{DEVICE}"


def test_a_member_names_the_case_that_records_it_not_the_one_its_reading_came_from() -> None:
    reading = {"check_id": "scid-5091", "devices": [DEVICE], "found_on_case": "another"}
    assert "found_on_case" not in control_members.control_member_evidence(reading)


# --- The cases, on PostgreSQL ------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemcontrolmember", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture(autouse=True)
def _loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The source lists the device failing every control; the gate confirms a new signal; opening is on."""

    async def read(_db: Any, _key: str, **_k: Any) -> source_control_reads.SourceRead:
        return source_control_reads.SourceRead(devices=[DEVICE], details={}, tried_at=NOW.isoformat())

    async def gate(_db: Any, row: Any, *, created: bool) -> None:
        if created:
            row.state, row.decision = "confirmed", {"outcome": "case"}

    async def opening_on(*_a: Any, **_k: Any) -> bool:
        return True

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(source_control_reads, "read_source", read)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", gate)
    monkeypatch.setattr(opening_pause, "is_on", opening_on)
    monkeypatch.setattr(case_join, "flag_decisions_on_join", nothing)


async def _case(session: Any, org: uuid.UUID, key: str, state: str = "new") -> CtemCase:
    case = CtemCase(organization_id=org, title="Control", remediation_kind="restore_control", keys=[key], state=state)
    session.add(case)
    await session.flush()
    return case


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


async def _sweep(session: Any, case: CtemCase, *, at: datetime = NOW) -> int:
    fix = case_fix.CaseFix(key=case.keys[0], kind="restore_control", title=case.title)
    moves = await control_members.record_control_members(session, case, fix, now=at)
    await session.flush()
    return moves.total


async def _signals(session: Any) -> list[CtemSignal]:
    rows = await session.execute(select(CtemSignal).execution_options(populate_existing=True))
    return list(rows.scalars())


async def _open_issues(session: Any, case: CtemCase) -> list[str]:
    rows = await session.execute(
        select(CtemCaseIssue.external_id).where(CtemCaseIssue.case_id == case.id, CtemCaseIssue.open.is_(True))
    )
    return list(rows.scalars())


async def _events(session: Any, case: CtemCase) -> int:
    rows = await session.execute(
        select(CtemCaseEvent.id).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == side.EVENT_KIND)
    )
    return len(list(rows.scalars()))


@pytest.mark.integration
@pytest.mark.parametrize("first_state", ["new", "resolved"])
async def test_a_device_failing_two_controls_is_an_open_issue_of_both_cases(first_state: str) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        a, b = await _case(session, org, HEALTH), await _case(session, org, SCID)
        await _sweep(session, a)
        on_a = await _open_issues(session, a)
        a.state = first_state
        await session.flush()
        await _sweep(session, b)
        stored = {s.case_id: s for s in await _signals(session)}
        assert set(stored) == {a.id, b.id}
        assert await _open_issues(session, a) == on_a == [str(stored[a.id].id)]
        assert await _open_issues(session, b) == [str(stored[b.id].id)]
        assert a.state == first_state and stored[a.id].seen_count == 1
        # Each signal keeps its own control's evidence.
        assert "check_id" not in stored[a.id].evidence and stored[a.id].evidence["health_status"] == "nosensordata"
        assert stored[b.id].evidence["check_id"] == "scid-5091"


@pytest.mark.integration
async def test_the_same_control_read_twice_is_one_signal_and_no_new_event() -> None:
    async with _database() as sessions, sessions() as session:
        case = await _case(session, await _org(session), SCID)
        await _sweep(session, case)
        before = await _events(session, case)
        assert before == 1
        assert await _sweep(session, case, at=NOW + timedelta(hours=1)) == 0
        assert await _events(session, case) == before
        # The intake itself: the same member seen again is a re-sighting of the one signal.
        row, created = await signal_record.record_signal(
            session,
            organization_id=case.organization_id,
            signal=side.signal_input(_member(SCID), case_id=case.id),
            recorded_via="listener",
            recorded_by="system",
            now=NOW + timedelta(hours=2),
            check_premise=True,
        )
        assert not created and row.seen_count == 2 and row.case_id == case.id
        assert len(await _signals(session)) == 1 and len(await _open_issues(session, case)) == 1


async def _stored_under_the_old_key(session: Any, on: CtemCase | None, key: str) -> CtemSignal:
    """A member signal as recorded before #6543: the device-only key, its evidence naming the control of *key*."""
    row = CtemSignal(
        id=uuid.uuid4(),
        organization_id=(await session.execute(select(Organization.id))).scalar_one(),
        trigger_path="control_decay",
        lens="inside",
        source_provider="defender",
        subject_kind="asset",
        subject_ref=DEVICE,
        dedupe_key=OLD_KEY,
        evidence={
            **(source_control_reads.member_evidence(HEALTH) or {}),
            **(source_control_reads.member_evidence(key) or {}),
        },
        state="case_opened" if on else "new",
        case_id=on.id if on else None,
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=NOW,
        last_seen_at=NOW,
        observed_at=NOW,
        seen_count=2,
    )
    session.add(row)
    await session.flush()
    if on is not None:
        session.add(CtemCaseIssue(case_id=on.id, source=SIGNAL_SOURCE, external_id=str(row.id), open=True))
        await session.flush()
    return row


def _recorded_event(case: CtemCase, signal: CtemSignal, key: str) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id,
        actor="system",
        kind=side.EVENT_KIND,
        at=NOW,
        issue=f"signal:{signal.id}",
        to_value=side.RECORDED,
        reason=json.dumps(
            {
                "subject": DEVICE,
                "source": control_members.CONTROL_MEMBER_SOURCE,
                "evidence": source_control_reads.member_evidence(key),
            }
        ),
    )


@pytest.mark.integration
@pytest.mark.parametrize("first_state", ["new", "resolved"])
async def test_a_device_the_old_key_left_on_another_case_joins_at_the_next_sweep(first_state: str) -> None:
    """The rows already hit: device-only key, attached to case A, evidence overwritten with control B's."""
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        a, b = await _case(session, org, HEALTH, first_state), await _case(session, org, SCID)
        old = await _stored_under_the_old_key(session, a, SCID)
        assert control_signals.control_fix_of(old) == control_signals.control_fix_of(
            _Named(source_control_reads.member_evidence(SCID))
        )
        session.add(_recorded_event(b, old, SCID))
        await session.flush()
        await _sweep(session, b)
        stored = {s.case_id: s for s in await _signals(session)}
        assert set(stored) == {a.id, b.id}
        assert stored[a.id].id == old.id and stored[a.id].seen_count == 2
        assert stored[b.id].dedupe_key == f"{OLD_KEY}:control/scid-5091"
        assert await _open_issues(session, b) == [str(stored[b.id].id)]
        assert await _open_issues(session, a) == [str(old.id)] and a.state == first_state
        # Once: the next sweep records nothing more.
        events = await _events(session, b)
        assert await _sweep(session, b, at=NOW + timedelta(hours=1)) == 0
        assert await _events(session, b) == events == 2 and len(await _signals(session)) == 2


class _Named:
    trigger_path = "control_decay"

    def __init__(self, evidence: Any) -> None:
        self.evidence = evidence


@pytest.mark.integration
async def test_a_member_already_on_this_controls_key_elsewhere_is_not_recorded_every_sweep() -> None:
    """The control's earlier case holds the device under this control's key: one history event, never one a sweep."""
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        earlier = await _case(session, org, SCID)
        await _sweep(session, earlier)
        earlier.state = "resolved"
        later = await _case(session, org, SCID)
        await _sweep(session, later)
        await _sweep(session, later, at=NOW + timedelta(hours=1))
        assert await _events(session, later) == 1


@pytest.mark.integration
@pytest.mark.parametrize(("stored_control", "met"), [(SCID, True), (HEALTH, False)])
async def test_a_waiting_signal_under_the_old_key_is_met_by_its_own_control_only(
    stored_control: str, met: bool
) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        case = await _case(session, org, SCID)
        old = await _stored_under_the_old_key(session, None, stored_control)
        row, created = await signal_record.record_signal(
            session,
            organization_id=org,
            signal=side.signal_input(_member(SCID), case_id=case.id),
            recorded_via="listener",
            recorded_by="system",
            now=NOW,
            check_premise=True,
        )
        assert (row.id == old.id) is met and created is not met
