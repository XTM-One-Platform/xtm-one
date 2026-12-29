"""#6416 on PostgreSQL: two findings on one asset are two signals; a changed claim is written on the case.

The store against the real schema: ``record_signal`` keys a ``new_exposure`` claim on what it found (the
ATT&CK technique), meets a signal recorded under the legacy key for the same finding, keeps the first
summary, writes a ``signal`` event on the case of a re-seen signal whose summary changed, and sends the
signal back to the scope gate when that case is closed.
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
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services import ctem_signals as signals
from app.services.ctem.cases import signal_record
from app.services.ctem.signals.case_link import COVERED_KIND
from tests.scratch_database import scratch_database, with_referenced_tables

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
NETWORK = {"summary": "Outbound connection to a blocked destination", "technique": "T1071.001"}
KEYCHAIN = {"summary": "Keychain dump by a scripting host", "technique": "T1555.001"}


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    tables = with_referenced_tables([CtemSignal.__table__, CtemCase.__table__, CtemCaseEvent.__table__])
    async with scratch_database("ctemfinding6416", tables=tables) as db:
        yield db.sessions


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary")
    session.add(org)
    await session.flush()
    return org.id


def _exposure(evidence: dict[str, Any], **extra: Any) -> signals.SignalInput:
    return signals.SignalInput(
        trigger_path="new_exposure",
        source_provider="manual",
        subject_kind="asset",
        subject_ref="LAPTOP-42",
        evidence=evidence,
        **extra,
    )


async def _record(session: Any, org: uuid.UUID, signal: signals.SignalInput, at: datetime) -> tuple[Any, bool]:
    return await signal_record.record_signal(
        session, organization_id=org, signal=signal, recorded_via="tool", recorded_by="u1", now=at
    )


async def test_two_findings_on_one_asset_are_two_signals_and_the_same_finding_is_one() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        first, created_first = await _record(session, org, _exposure(NETWORK), T0)
        other, created_other = await _record(session, org, _exposure(KEYCHAIN), T0 + timedelta(days=2))
        again, created_again = await _record(session, org, _exposure(NETWORK), T0 + timedelta(days=3))
        await session.commit()
        rows = (await session.execute(select(CtemSignal))).scalars().all()
    assert (created_first, created_other, created_again) == (True, True, False)
    assert len(rows) == 2 and first.id == again.id != other.id
    assert again.seen_count == 2


async def test_a_signal_under_the_legacy_key_is_met_for_the_same_finding_only() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        legacy = "new_exposure:asset:laptop-42"
        old, _ = await _record(session, org, _exposure(NETWORK, dedupe_key=legacy), T0)
        await session.commit()
        same, created_same = await _record(session, org, _exposure(NETWORK), T0 + timedelta(hours=1))
        other, created_other = await _record(session, org, _exposure(KEYCHAIN), T0 + timedelta(hours=2))
        await session.commit()
    assert created_same is False and same.id == old.id and same.dedupe_key == legacy
    assert created_other is True and other.id != old.id


async def _resolved_case(session: Any, org: uuid.UUID, row: Any) -> CtemCase:
    """A resolved case holding *row*, committed."""
    case = CtemCase(
        organization_id=org,
        vertical="cyber",
        title="Routine tool action",
        remediation_kind="manual",
        keys=[],
        pinned_issues=[],
        state="resolved",
        state_since=T0,
        resolution_kind="not_relevant",
        created_at=T0,
    )
    session.add(case)
    await session.flush()
    row.state, row.case_id = "case_opened", case.id
    await session.commit()
    return case


PORT = "Remote access port reachable from the internet"
TOOL = "Unsanctioned remote access tool, no approval record found"
FACTS = {"rule": "remote-tools", "counts": {"processes": 4}}


@pytest.mark.parametrize("first_label", [PORT, None], ids=["labelled", "unlabelled"])
async def test_a_finding_named_by_its_label_alone_never_joins_the_resolved_case_of_another(
    first_label: str | None,
) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        # Recorded before the label joined the key: the asset alone.
        legacy = "new_exposure:asset:laptop-42"
        old = _exposure({"summary": "Port open"}, subject_label=first_label, dedupe_key=legacy)
        row, _ = await _record(session, org, old, T0)
        case = await _resolved_case(session, org, row)
        found = _exposure(FACTS, subject_label=TOOL)
        other, created = await _record(session, org, found, T0 + timedelta(days=3))
        await session.commit()
        again, created_again = await _record(session, org, found, T0 + timedelta(days=4))
        await session.commit()
        first = await session.get(CtemSignal, row.id, populate_existing=True)
    assert created is True and other.id != row.id and (other.state, other.case_id) == ("new", None)
    # The first signal is untouched: its label, its evidence, its count and its case.
    assert first is not None and (first.subject_label, first.evidence) == (first_label, {"summary": "Port open"})
    assert (first.seen_count, first.case_id) == (1, case.id)
    # The same finding again is the same signal.
    assert created_again is False and again.id == other.id and again.seen_count == 2


async def test_the_same_label_meets_the_signal_recorded_before_the_label_joined_the_key() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        legacy = "new_exposure:asset:laptop-42"
        old, _ = await _record(session, org, _exposure(FACTS, subject_label=TOOL, dedupe_key=legacy), T0)
        await session.commit()
        same, created = await _record(session, org, _exposure(FACTS, subject_label=TOOL), T0 + timedelta(days=1))
        await session.commit()
    assert created is False and same.id == old.id and (same.dedupe_key, same.seen_count) == (legacy, 2)


async def test_another_label_under_a_callers_own_key_is_written_on_the_closed_case_once() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        own = "agent:remote-access:laptop-42"
        old = _exposure({"summary": "Port open"}, subject_label=PORT, dedupe_key=own)
        row, _ = await _record(session, org, old, T0)
        case = await _resolved_case(session, org, row)
        found = _exposure(FACTS, subject_label=TOOL, dedupe_key=own)
        seen, _ = await _record(session, org, found, T0 + timedelta(days=3))
        assert seen.joined_case == {"case_id": str(case.id), "case_state": "resolved", "back_to_gate": True}
        assert (seen.state, seen.case_id, seen.gate_fields_changed) == ("new", None, True)
        await session.commit()
        again, _ = await _record(session, org, found, T0 + timedelta(days=4))
        await session.commit()
        assert again.joined_case is None and again.gate_fields_changed is False
        events = (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id))).scalars().all()
    # #6703: beside the claim, one record of what the signal said at the close.
    assert sorted(e.kind for e in events) == [COVERED_KIND, "signal"]
    assert [(e.from_value, e.to_value) for e in events if e.kind == "signal"] == [("Port open", TOOL)]
    assert again.subject_label == PORT and again.evidence["summary"] == "Port open"
    assert again.evidence[signals.LATER_SUMMARIES_EVIDENCE] == [TOOL]


async def test_a_listener_delivery_keeps_its_key_and_takes_the_latest_label() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        for at, label in ((T0, PORT), (T0 + timedelta(days=1), TOOL)):
            row, _ = await signal_record.record_signal(
                session,
                organization_id=org,
                signal=_exposure(FACTS, subject_label=label),
                recorded_via="listener",
                recorded_by="system",
                now=at,
            )
        await session.commit()
    assert (row.dedupe_key, row.seen_count, row.subject_label) == ("new_exposure:asset:laptop-42", 2, TOOL)


async def test_a_changed_summary_on_a_closed_case_is_written_and_sends_the_signal_back_to_the_gate() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        row, _ = await _record(session, org, _exposure({"summary": "One routine tool action"}), T0)
        case = await _resolved_case(session, org, row)
        larger = {"summary": "The same action repeated twenty times"}
        seen, created = await _record(session, org, _exposure(larger), T0 + timedelta(minutes=14))
        await session.commit()
        events = (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id))).scalars().all()
        stored = await session.get(CtemSignal, row.id, populate_existing=True)
    assert created is False and seen.id == row.id
    assert stored is not None and (stored.state, stored.case_id) == ("new", None)
    assert stored.evidence["summary"] == "One routine tool action"
    assert stored.evidence[signals.LATER_SUMMARIES_EVIDENCE] == ["The same action repeated twenty times"]
    assert seen.gate_fields_changed is True
    # #6703: beside the claim, one record of what the signal said at the close.
    assert sorted(e.kind for e in events) == [COVERED_KIND, "signal"]
    assert [(e.from_value, e.to_value, e.reason) for e in events if e.kind == "signal"] == [
        (
            "One routine tool action",
            "The same action repeated twenty times",
            signals.CHANGED_EVIDENCE_CLOSED_REASON,
        )
    ]
