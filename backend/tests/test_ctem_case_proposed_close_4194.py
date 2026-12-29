"""#4194: the close the sweep proposes to a person-held gate is the recommended option of its open decision."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset_record import OrganizationAssetChange, OrganizationAssetRecord
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_drift_declared as drift
from app.services.ctem.cases import case_topics, observed_hosts
from app.services.ctem.scoping import pending_events
from app.services.decision_ask import MAX_OPTIONS

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
HOST = "kibana.tenant.corp.example"
ASK = {
    "question": "Approve the remediation of this case?",
    "context": "The case waits for a person.",
    "options": [
        {"key": "A", "label": "Approve the remediation"},
        {"key": "B", "label": "Reject"},
    ],
    "recommendation": "A",
}


# ── the ask, pure ───────────────────────────────────────────────────────


def _option() -> dict[str, str]:
    return retire.close_option(
        evidence="host declared since", reason="host declared since: x", resolution="not_relevant"
    )


def test_the_close_option_is_added_and_recommended() -> None:
    ask = retire.with_close_option(ASK, _option())
    assert ask is not None
    assert [o["key"] for o in ask["options"]] == ["A", "B", retire.PROPOSED_CLOSE_OPTION]
    assert ask["recommendation"] == retire.PROPOSED_CLOSE_OPTION
    assert ask["question"] == ASK["question"]
    # The stored ask is never changed in place.
    assert ASK["recommendation"] == "A" and len(ASK["options"]) == 2


def test_an_ask_that_offers_the_close_already_is_left_as_it_is() -> None:
    ask = retire.with_close_option(ASK, _option())
    assert retire.with_close_option(ask, _option()) is None


def test_a_full_ask_gives_up_its_last_option_for_the_close() -> None:
    full = {"question": "q", "options": [{"key": str(n), "label": f"o{n}"} for n in range(MAX_OPTIONS)]}
    ask = retire.with_close_option(full, _option())
    assert ask is not None and len(ask["options"]) == MAX_OPTIONS
    assert ask["options"][-1]["key"] == retire.PROPOSED_CLOSE_OPTION


def test_the_option_says_what_the_sweep_concluded() -> None:
    option = _option()
    assert option["label"] == "Close: host declared since"
    assert "not relevant" in option["effect"] and "host declared since: x" in option["effect"]


# ── the sweeps, on PostgreSQL ───────────────────────────────────────────


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("ctemproposedclose", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


async def _case(session: Any, org: uuid.UUID, *, subject: str, path: str, dedupe_key: str) -> CtemCase:
    case = CtemCase(
        organization_id=org,
        vertical="cyber",
        title=f"Review {subject}",
        remediation_kind="manual",
        keys=[f"manual:asset/{subject}"],
        pinned_issues=[],
        state="waiting_decision",
        trigger_path=path,
        validations=[],
    )
    session.add(case)
    await session.flush()
    signal = CtemSignal(
        organization_id=org,
        trigger_path=path,
        lens="outside",
        source_provider="shodan",
        subject_kind="asset",
        subject_ref=subject,
        dedupe_key=dedupe_key,
        state="case_opened",
        case_id=case.id,
        evidence={"ips": ["203.0.113.35"]},
        recorded_via="listener",
        recorded_by="system",
    )
    session.add(signal)
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    return case


async def _removed_case(session: Any, org: uuid.UUID, subject: str = "old-ci") -> CtemCase:
    """A case on an asset whose record the change log shows deleted: a removal still goes to the gate (#4381)."""
    session.add(
        OrganizationAssetChange(
            organization_id=org,
            entity="record",
            entity_id=uuid.uuid4(),
            op="delete",
            before={"name": subject, "source": "intune"},
            after=None,
        )
    )
    return await _case(session, org, subject=subject, path="stale_asset", dedupe_key=f"d-{uuid.uuid4().hex}")


def _gate(case_id: uuid.UUID) -> WorkItem:
    return WorkItem(
        title="Approve the remediation",
        correlation_key=f"ctem:remediation:{case_id}",
        status="blocked",
        needs_human=True,
        ask=dict(ASK),
        payload={},
    )


def _holds(monkeypatch: pytest.MonkeyPatch) -> None:
    async def gate(_db: object, _case: object) -> bool:
        return True

    monkeypatch.setattr(retire, "_gate_holds", gate)


def _declared(monkeypatch: pytest.MonkeyPatch) -> None:
    asset = SimpleNamespace(name=HOST, external_id="", fqdn="", hostname="", ip=[], owner="web team", source="openaev")

    async def index(_db: object, _org: object) -> Any:
        return observed_hosts.declared_hosts(SimpleNamespace(owned_domains=["corp.example"], assets_exposure=[asset]))

    monkeypatch.setattr(drift, "declared_index", index)


async def _item(session: Any, item_id: uuid.UUID) -> Any:
    item = await session.get(WorkItem, item_id)
    assert item is not None
    return item


async def _case_row(session: Any, case_id: uuid.UUID) -> Any:
    case = await session.get(CtemCase, case_id)
    assert case is not None
    return case


async def _notes(session: Any, case_id: uuid.UUID) -> list[str]:
    rows = await session.execute(
        select(CtemCaseEvent.reason).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "note")
    )
    return [r for r in rows.scalars().all() if r and r.startswith(retire.PROPOSED_CLOSE)]


@pytest.mark.integration
async def test_a_drift_case_held_by_a_person_gets_the_close_recommended_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _holds(monkeypatch)
    _declared(monkeypatch)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            case = await _case(
                session,
                org,
                subject=HOST,
                path="surface_drift",
                dedupe_key=f"surface_drift:attack_surface:{HOST}:new_host",
            )
            gate = _gate(case.id)
            session.add(gate)
            await session.commit()
            ids = (case.id, gate.id)
        for _ in range(2):
            async with sessions() as session:
                assert await drift.close_declared_drift_cases(session, now=NOW) == 0
                await session.commit()
        async with sessions() as session:
            assert (await _case_row(session, ids[0])).state == "waiting_decision"
            item = await _item(session, ids[1])
            assert item.status == "blocked" and item.needs_human is True
            keys = [o["key"] for o in item.ask["options"]]
            # The second sweep adds nothing: one close option, one note.
            assert keys == ["A", "B", retire.PROPOSED_CLOSE_OPTION]
            assert item.ask["recommendation"] == retire.PROPOSED_CLOSE_OPTION
            proposed = item.payload[retire.PROPOSED_CLOSE_PAYLOAD]
            assert proposed["evidence"] == drift.DECLARED_SINCE and proposed["resolution"] == drift.RESOLUTION
            assert len(await _notes(session, ids[0])) == 1


@pytest.mark.integration
async def test_a_removed_asset_case_proposed_before_the_fix_gets_the_option_at_the_next_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The backfill: the note written by an earlier sweep stays single, the open decision gets the option."""
    _holds(monkeypatch)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            case = await _removed_case(session, org)
            gate = _gate(case.id)
            session.add(gate)
            await session.commit()
            ids = (case.id, gate.id)
        async with sessions() as session:
            # What the sweep wrote before the fix: the note alone, the decision untouched.
            assert await retire.close_retired_asset_cases(session, now=NOW) == 0
            item = await _item(session, ids[1])
            item.ask = dict(ASK)
            item.payload = {}
            await session.commit()
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == 0
            await session.commit()
        async with sessions() as session:
            item = await _item(session, ids[1])
            assert item.ask["recommendation"] == retire.PROPOSED_CLOSE_OPTION
            assert item.payload[retire.PROPOSED_CLOSE_PAYLOAD]["evidence"] == retire.REMOVED
            assert len(await _notes(session, ids[0])) == 1


@pytest.mark.integration
async def test_an_archived_asset_case_resolves_through_the_held_gate_4381(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4381 (the #4330 ruling): the source's archive tag resolves the case; the held decision is cancelled."""
    _holds(monkeypatch)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(
                OrganizationAssetRecord(
                    organization_id=org,
                    source="github",
                    external_id="789",
                    name="old-ci",
                    name_key=retire.subject_key("old-ci"),
                    category="source_code",
                    fields={"name": "old-ci", "category": "source_code", "status": "inactive", "tags": ["archived"]},
                )
            )
            case = await _case(session, org, subject="old-ci", path="stale_asset", dedupe_key=f"d-{uuid.uuid4().hex}")
            gate = _gate(case.id)
            session.add(gate)
            await session.commit()
            ids = (case.id, gate.id)
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == 1
            await session.commit()
        async with sessions() as session:
            stored = await _case_row(session, ids[0])
            assert stored.state == "resolved" and stored.resolution_kind == retire.RESOLUTION
            item = await _item(session, ids[1])
            assert item.status == "cancelled" and item.needs_human is False
            assert retire.SOURCE_CLOSE in item.result and "read 2026-12-08T09:00:00Z" in item.result
            assert "old-ci" in item.result
            assert await _notes(session, ids[0]) == []


@pytest.mark.integration
async def test_the_answered_close_resolves_the_case_through_the_close_path(monkeypatch: pytest.MonkeyPatch) -> None:
    _holds(monkeypatch)
    _declared(monkeypatch)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            case = await _case(
                session,
                org,
                subject=HOST,
                path="surface_drift",
                dedupe_key=f"surface_drift:attack_surface:{HOST}:new_host",
            )
            gate = _gate(case.id)
            other = WorkItem(
                title="Validate the fix",
                correlation_key=f"ctem:validation:{case.id}",
                status="open",
                needs_human=False,
                payload={},
            )
            session.add_all([gate, other])
            await session.commit()
            ids = (case.id, gate.id, other.id)
        async with sessions() as session:
            await drift.close_declared_drift_cases(session, now=NOW)
            await session.commit()
        async with sessions() as session:
            item = await _item(session, ids[1])
            events = pending_events.PendingEvents()
            assert await retire.apply_proposed_close(session, item, answered_by="ana", now=NOW, events=events)
            await session.commit()
            assert [name for name, _, _ in events.items] == [case_topics.CASE_RESOLVED]
        async with sessions() as session:
            closed = await _case_row(session, ids[0])
            assert closed.state == "resolved" and closed.resolution_kind == drift.RESOLUTION
            answered = await _item(session, ids[1])
            assert answered.status == "done" and "ana" in answered.result
            assert (await _item(session, ids[2])).status == "cancelled"
            members = (
                await session.execute(select(CtemCaseIssue.open).where(CtemCaseIssue.case_id == ids[0]))
            ).scalars()
            assert not any(members)
            # A case already closed closes nothing again.
            assert not await retire.apply_proposed_close(session, answered, answered_by="ana", now=NOW)
