# SPDX-License-Identifier: Apache-2.0

"""#5144: the declared-host drift sweep never closes a case whose approved validation has not run.

* a ``validating`` case, or one whose validation gate was answered with an option that starts the
  check and no validation since, is left as it is: no close, no proposal, its decision kept;
* a gate still waiting gets the close proposed, never applied (#3802 unchanged);
* once the validation ran with no open port, the sweep may resolve the case;
* a merged asset holding the drift's own OpenAEV record declares the host only through another
  record written before the drift;
* the one-off upgrade repair reopens a case the sweep closed over an approved validation.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_drift_declared as drift
from app.services.ctem.cases import observed_hosts
from app.services.ctem.repairs import drift_validation_reopen as reopen
from app.services.inventory import asset_identity as identity
from app.services.inventory import asset_store as store

NOW = datetime(2026, 12, 12, 6, 30, tzinfo=UTC)
SEEN = NOW - timedelta(hours=1)
ASSET_ID = "8a2f6c1e-4b7d-4e0a-9c3b-5d1e2f3a4b5c"
HOST = "edge.customer.example"
GATE = "ctem.validation.non_readonly"


def _inventory(refs: set[tuple[str, str]], since: dict[tuple[str, str], datetime]) -> store.IdentifierIndex:
    """One merged asset named *HOST*, holding *refs*, each first written at *since*."""
    out = store.IdentifierIndex()
    asset_id = uuid.uuid4()
    identifiers = {"hostname": [HOST]}
    record = identity.SourceRecord(source="lookup", external_id="", identifiers=identifiers)
    for kind in store.LOOKUP_KINDS:
        for key in record.keys(kind):
            out.held.setdefault((kind, key), set()).add(asset_id)
    for key in store._hostname_fqdns(identifiers):
        out.held.setdefault(("fqdn", key), set()).add(asset_id)
    out.by_name.setdefault(store._key(HOST), set()).add(asset_id)
    out.assets[asset_id] = store.InventoryIdentity(
        id=asset_id, name=HOST, source="openaev", refs=set(refs), ref_since=dict(since)
    )
    return out


OWN = ("openaev", ASSET_ID)
OTHER = ("opencrq", "crq-7")
#: The report's inventory: the drift's own OpenAEV record and an OpenCRQ record of the same sighting.
SAME_SIGHTING = _inventory({OWN, OTHER}, {OWN: SEEN, OTHER: SEEN + timedelta(minutes=2)})
#: An OpenCRQ record written a week before the drift: a real declaration.
DECLARED_BEFORE = _inventory({OWN, OTHER}, {OWN: SEEN, OTHER: SEEN - timedelta(days=7)})


def _index(inventory: store.IdentifierIndex) -> drift.DeclaredIndex:
    profile = SimpleNamespace(owned_domains=[], assets_exposure=[])
    return drift.DeclaredIndex(observed_hosts.declared_hosts(profile), inventory)


def _pure_signal() -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="surface_drift",
        dedupe_key=f"surface_drift:openaev:{ASSET_ID}",
        subject_ref=ASSET_ID,
        first_seen_at=SEEN,
        evidence={"event": "asset_created", "internet_facing": True, "hostnames": [HOST]},
    )


# ── the match, pure ─────────────────────────────────────────────────────


def test_a_record_of_the_same_sighting_merged_with_the_own_one_declares_nothing() -> None:
    assert drift.declared_record(_index(SAME_SIGHTING), _pure_signal()) is None


def test_a_record_written_before_the_drift_still_declares_it() -> None:
    record = drift.declared_record(_index(DECLARED_BEFORE), _pure_signal())
    assert record is not None and record["name"] == HOST


def test_a_record_with_no_known_first_write_still_declares_it() -> None:
    # #4371 unchanged: a merged asset read without its record dates keeps its declaration.
    unknown = _inventory({OWN, OTHER}, {})
    assert drift.declared_record(_index(unknown), _pure_signal()) is not None


# ── the approved validation, pure ───────────────────────────────────────


def _gate_event(outcome: str, at: datetime, option: str = "") -> Any:
    return SimpleNamespace(kind="gate", from_value=GATE, to_value=outcome, at=at, evidence=option or None)


def test_an_approved_validation_not_run_is_pending() -> None:
    events = [_gate_event("waited", SEEN), _gate_event("answered", SEEN + timedelta(minutes=5), "approve_once")]
    assert retire.validation_pending(events, []) is True


def test_a_validation_written_after_the_answer_ends_the_wait() -> None:
    answered = SEEN + timedelta(minutes=5)
    events = [_gate_event("waited", SEEN), _gate_event("answered", answered, "approve_once")]
    later = [{"result": "not_exposed", "at": (answered + timedelta(minutes=3)).isoformat()}]
    assert retire.validation_pending(events, later) is False


def test_a_declined_or_still_waiting_gate_is_not_pending() -> None:
    assert retire.validation_pending([_gate_event("answered", SEEN, "decline")], []) is False
    assert retire.validation_pending([_gate_event("waited", SEEN)], []) is False


# ── the sweep, on PostgreSQL ────────────────────────────────────────────


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("ctemdriftvalidation", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


ASK = {
    "question": "Run an active port check on this host?",
    "context": "The host answers on the internet and no port was read.",
    "options": [{"key": "approve_once", "label": "Run it once"}, {"key": "decline", "label": "Do not run it"}],
    "recommendation": "approve_once",
}


async def _drift_case(
    session: Any,
    *,
    state: str,
    validations: list[dict[str, Any]] | None = None,
    org_id: uuid.UUID | None = None,
) -> CtemCase:
    if org_id is None:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        org_id = org.id
    case = CtemCase(
        organization_id=org_id,
        vertical="cyber",
        title=f"New internet-facing host {HOST}",
        remediation_kind="manual",
        keys=[f"manual:asset/{HOST}"],
        pinned_issues=[],
        state=state,
        trigger_path="surface_drift",
        validations=validations or [],
    )
    session.add(case)
    await session.flush()
    signal = CtemSignal(
        organization_id=org_id,
        trigger_path="surface_drift",
        lens="outside",
        source_provider="openaev",
        subject_kind="asset",
        subject_ref=ASSET_ID,
        dedupe_key=f"surface_drift:openaev:{ASSET_ID}:{case.id}",
        state="case_opened",
        case_id=case.id,
        evidence={"event": "asset_created", "internet_facing": True, "hostnames": [HOST]},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=SEEN,
    )
    session.add(signal)
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    session.add(
        CtemCaseEvent(case_id=case.id, actor="system", kind="gate", at=SEEN, from_value=GATE, to_value="waited")
    )
    return case


def _answer(case: CtemCase, at: datetime, option: str = "approve_once") -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id, actor="u-1", kind="gate", at=at, from_value=GATE, to_value="answered", evidence=option
    )


def _decision(case_id: uuid.UUID, *, answered: bool) -> WorkItem:
    return WorkItem(
        title="Run an active port check",
        correlation_key=f"ctem:validation:{case_id}",
        status="done" if answered else "blocked",
        needs_human=not answered,
        ask=dict(ASK),
        payload={},
        result="approve_once" if answered else None,
    )


def _world(monkeypatch: pytest.MonkeyPatch, inventory: store.IdentifierIndex, *, holds: bool) -> None:
    async def index(_db: object, _org: object) -> Any:
        return _index(inventory)

    async def gate(_db: object, _case: object) -> bool:
        return holds

    monkeypatch.setattr(drift, "declared_index", index)
    monkeypatch.setattr(retire, "_gate_holds", gate)


async def _declared_events(session: Any, case_id: uuid.UUID) -> list[str]:
    rows = (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id))).scalars().all()
    return [
        str(e.reason or "") for e in rows if drift.DECLARED_SINCE in str(e.reason or "") or e.to_value == "resolved"
    ]


@pytest.mark.integration
@pytest.mark.parametrize("inventory", [SAME_SIGHTING, DECLARED_BEFORE], ids=["same-sighting", "declared-before"])
async def test_a_validating_case_with_an_approved_check_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, inventory: store.IdentifierIndex
) -> None:
    # The report: the person answered approve_once, the case moved to validating, the run has not started.
    # No gate waits any more (the bug's condition): only the approved validation holds the case.
    _world(monkeypatch, inventory, holds=False)
    async with _database() as sessions:
        async with sessions() as session:
            case = await _drift_case(session, state="validating")
            session.add(_answer(case, SEEN + timedelta(minutes=5)))
            item = _decision(case.id, answered=True)
            session.add(item)
            await session.commit()
            ids = (case.id, item.id)
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 0
            await session.commit()
        async with sessions() as session:
            row = await session.get(CtemCase, ids[0])
            assert row is not None and row.state == "validating" and row.resolution_kind is None
            decision = await session.get(WorkItem, ids[1])
            assert decision is not None and decision.status == "done" and decision.result == "approve_once"
            assert await _declared_events(session, ids[0]) == []


@pytest.mark.integration
async def test_an_approved_check_not_run_holds_a_case_out_of_validating(monkeypatch: pytest.MonkeyPatch) -> None:
    # Another decision of the case kept it in waiting_decision: the approved check is still owed.
    _world(monkeypatch, DECLARED_BEFORE, holds=False)
    async with _database() as sessions:
        async with sessions() as session:
            case = await _drift_case(session, state="waiting_decision")
            session.add(_answer(case, SEEN + timedelta(minutes=5)))
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 0
            await session.commit()
        async with sessions() as session:
            row = await session.get(CtemCase, case_id)
            assert row is not None and row.state == "waiting_decision"
            assert await _declared_events(session, case_id) == []


@pytest.mark.integration
async def test_a_gate_still_waiting_gets_the_close_proposed(monkeypatch: pytest.MonkeyPatch) -> None:
    # #3802 unchanged: nobody answered yet, the close is put before the person, never applied.
    _world(monkeypatch, DECLARED_BEFORE, holds=True)
    async with _database() as sessions:
        async with sessions() as session:
            case = await _drift_case(session, state="waiting_decision")
            item = _decision(case.id, answered=False)
            session.add(item)
            await session.commit()
            ids = (case.id, item.id)
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 0
            await session.commit()
        async with sessions() as session:
            row = await session.get(CtemCase, ids[0])
            assert row is not None and row.state == "waiting_decision"
            decision = await session.get(WorkItem, ids[1])
            assert decision is not None and decision.status == "blocked"
            assert retire.PROPOSED_CLOSE_PAYLOAD in (decision.payload or {})


@pytest.mark.integration
async def test_the_sweep_resolves_once_the_validation_ran_with_no_open_port(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, DECLARED_BEFORE, holds=False)
    answered = SEEN + timedelta(minutes=5)
    ran = {
        "provider": "openaev",
        "kind": "validation",
        "ref": "check-1",
        "result": "not_exposed",
        "conclusive": True,
        "at": (answered + timedelta(minutes=10)).isoformat(),
    }
    async with _database() as sessions:
        async with sessions() as session:
            case = await _drift_case(session, state="analyzing", validations=[ran])
            session.add(_answer(case, answered))
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 1
            await session.commit()
        async with sessions() as session:
            row = await session.get(CtemCase, case_id)
            assert row is not None and row.state == "resolved"


# ── the one-off reopen, on PostgreSQL ───────────────────────────────────


async def _closed_over_validation(
    session: Any, *, from_state: str, answered: bool, org_id: uuid.UUID | None = None
) -> uuid.UUID:
    case = await _drift_case(session, state="resolved", org_id=org_id)
    case.resolution_kind = drift.RESOLUTION
    if answered:
        session.add(_answer(case, SEEN + timedelta(minutes=5)))
    session.add(
        CtemCaseEvent(
            case_id=case.id,
            actor="system",
            kind="state",
            at=SEEN + timedelta(minutes=10),
            from_value=from_state,
            to_value="resolved",
            reason=f"{drift.DECLARED_SINCE}: {HOST}",
            evidence=drift.DECLARED_SINCE,
        )
    )
    member = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalar_one()
    member.open = False
    session.add(
        CtemCaseEvent(
            case_id=case.id,
            actor="system",
            kind="issue_closed",
            at=SEEN + timedelta(minutes=10),
            issue=f"signal:{member.external_id}",
            evidence=drift.DECLARED_SINCE,
        )
    )
    await session.flush()
    return case.id


@pytest.mark.integration
async def test_the_repair_reopens_a_case_closed_over_an_approved_validation_once() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            from_validating = await _closed_over_validation(
                session, from_state="validating", answered=True, org_id=org.id
            )
            from_waiting = await _closed_over_validation(
                session, from_state="waiting_decision", answered=True, org_id=org.id
            )
            never_asked = await _closed_over_validation(session, from_state="analyzing", answered=False, org_id=org.id)
            await session.commit()
        async with sessions() as session:
            assert await reopen.reopen_validation_declared_closes(session, now=NOW) == 2
            await session.commit()
        async with sessions() as session:
            for case_id in (from_validating, from_waiting):
                row = await session.get(CtemCase, case_id)
                assert row is not None and row.state == "validating" and row.resolution_kind is None
                members = (
                    await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id))
                ).scalars()
                assert all(m.open for m in members)
            kept = await session.get(CtemCase, never_asked)
            assert kept is not None and kept.state == "resolved"
        async with sessions() as session:
            # Idempotent: a reopened case is no longer resolved.
            assert await reopen.reopen_validation_declared_closes(session, now=NOW) == 0


@pytest.mark.integration
async def test_the_repair_reads_every_candidate_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    # A batch of one candidate: the keyset paging must still reach every declared close.
    monkeypatch.setattr(reopen, "CANDIDATE_BATCH", 1)
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            for _ in range(3):
                await _closed_over_validation(session, from_state="analyzing", answered=False, org_id=org.id)
            owed = [
                await _closed_over_validation(session, from_state="validating", answered=True, org_id=org.id)
                for _ in range(2)
            ]
            await session.commit()
        async with sessions() as session:
            assert await reopen.reopen_validation_declared_closes(session, now=NOW) == 2
            await session.commit()
        async with sessions() as session:
            for case_id in owed:
                row = await session.get(CtemCase, case_id)
                assert row is not None and row.state == "validating"
