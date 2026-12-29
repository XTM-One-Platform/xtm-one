"""CTEM ticketing sync on PostgreSQL (#917): one ticket per case, status mapping kept, organizations apart.

The sync layer against the real schema: the scheduled pass never opens a
ticket (only the Mobilization role's call gated by ``ctem.mobilize`` does); a
case gets exactly one ticket however often that call and the pass replay, a
call that lost its case write finds the ticket again by its correlation
instead of opening a second one, the ticket's sync record survives a reload of
the row, a ticket moved to done asks the re-test once and never resolves the
case, and a case of another organization is never touched.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.user import User
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_merge
from app.services.ctem.cases import cases_store as store
from app.services.ctem.scoping import open_cases, pending_events
from app.services.ctem.ticketing import ticket_sync
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing.ticket_contract import TicketingError
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_ticketing import FakeAdapter

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 21, 18, 0, tzinfo=UTC)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:

    async with scratch_database("ctemticketing", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture(autouse=True)
def _gate_opens_a_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source read's signal opens its case (#1529): the scope gate decides ``case`` here."""
    from app.services.ctem.scoping import scope_gate_store as gate_store

    async def evaluate(db: object, row: Any, **_: object) -> None:
        row.state = "confirmed"
        row.decision = {"outcome": "case", "state": "confirmed"}

    monkeypatch.setattr(gate_store, "evaluate", evaluate)


def _issue(ext: str, cve: str) -> SourceIssue:
    return SourceIssue(
        source="opencti",
        external_id=ext,
        name=cve,
        cve=cve,
        product="nginx",
        vendor="F5",
        fixed_version="1.30.7",
        cvss=9.2,
    )


async def _mobilized_case(session, *, severity: str = "P1", primary: bool = True) -> tuple[uuid.UUID, uuid.UUID]:
    """One organization with one case in progress (it passed Mobilize); answers the organization and case ids."""
    org = Organization(
        id=uuid.uuid4(),
        name=f"Org {uuid.uuid4().hex[:6]}",
        role="primary" if primary else "tracked",
        relationship=None if primary else "customer",
    )
    user = User(
        id=uuid.uuid4(), email=f"ctem-{uuid.uuid4().hex[:8]}@test.local", full_name="Owner", hashed_password="x"
    )
    session.add_all([org, user])
    await session.flush()
    await store.apply_recompute(
        session, organization_id=org.id, vertical="cyber", issues=[_issue("v1", "CVE-1")], now=NOW
    )
    case = (await session.execute(select(CtemCase).where(CtemCase.organization_id == org.id))).scalar_one()
    await store.update_case(
        session, case, actor=str(user.id), actor_kind="user", state="remediating", owner_user_id=user.id, now=NOW
    )
    case.severity = severity
    await session.commit()
    return org.id, case.id


def _declare(monkeypatch, organization_id: uuid.UUID, adapter: FakeAdapter) -> None:
    """The organization's Default ticket behaviour (#5258) is answered by *adapter*."""
    from app.services.ctem.ticketing import ticket_behaviors as tb

    row = type("V", (), {"organization_id": organization_id})()
    default = tb.Behavior(
        id=tb.DEFAULT_ID, row_id=None, name=tb.DEFAULT_NAME, is_default=True, integration="jira-int", project="ITS"
    )

    async def _current(db, organization_id=None):
        return row

    async def _load(db, org_id):
        return tb.TicketBehaviors(default_behavior=default if org_id == organization_id else None)

    async def _adapter(db, *, target=None, repository=""):
        return adapter

    monkeypatch.setattr(oc, "current_version", _current)
    monkeypatch.setattr(tb, "load", _load)
    monkeypatch.setattr(tk, "adapter_for", _adapter)


async def _mobilize(sessions, case_id: uuid.UUID, now: datetime = NOW) -> dict:
    """The Mobilization role's call once the case passed Mobilize (the gated create)."""
    async with sessions() as session:
        case = await session.get(CtemCase, case_id)
        answer = await tk.sync_one(session, case, create=True, now=now)
        await session.commit()
    return answer


async def _ticket_events(session, case_id: uuid.UUID) -> list[CtemCaseEvent]:
    rows = await session.execute(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "ticket")
    )
    return list(rows.scalars())


async def test_the_pass_opens_nothing_and_replays_and_a_lost_case_write_keep_one_ticket(monkeypatch):
    adapter = FakeAdapter()
    async with _database() as sessions:
        async with sessions() as session:
            org_id, case_id = await _mobilized_case(session)
        _declare(monkeypatch, org_id, adapter)

        async with sessions() as session:
            counts = await ticket_sync.sync_cases(session, now=NOW)
            await session.commit()
        assert counts["created"] == 0 and adapter.created == 0

        for _ in range(3):
            await _mobilize(sessions, case_id)
            async with sessions() as session:
                await ticket_sync.sync_cases(session, now=NOW)
                await session.commit()
        assert adapter.created == 1

        async with sessions() as session:
            case = await session.get(CtemCase, case_id)
            assert [t["key"] for t in case.tickets] == ["ITS-1"]
            sync = case.tickets[0]["sync"]
            assert (sync["state"], sync["correlation"]) == ("in_sync", tk.correlation_of(case))
            assert len(await _ticket_events(session, case_id)) == 1
            # A run that created the ticket then lost its case write: the row has no ticket.
            case.tickets = []
            await session.commit()

        answer = await _mobilize(sessions, case_id, NOW + timedelta(minutes=5))
        assert answer["action"] == "created" and not answer["created"] and adapter.created == 1

        async with sessions() as session:
            case = await session.get(CtemCase, case_id)
            assert [t["key"] for t in case.tickets] == ["ITS-1"]


async def test_the_creation_is_on_the_row_before_the_tracker_is_called_and_a_lost_answer_opens_no_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#6871: another worker reads the creation while the tracker answers; a cut run leaves it on the case."""
    adapter = FakeAdapter()
    create = adapter.create
    seen: list[dict[str, Any]] = []
    async with _database() as sessions:
        async with sessions() as session:
            org_id, case_id = await _mobilized_case(session)
        _declare(monkeypatch, org_id, adapter)

        async def _cut(draft: Any) -> None:
            made = await create(draft)
            stamped = replace(made, created_at=(NOW + timedelta(seconds=1)).isoformat(), referenced=True)
            adapter.tickets[made.key] = stamped
            async with sessions() as other:
                seen.extend((await other.get(CtemCase, case_id)).tickets)
                assert await _ticket_events(other, case_id) == []
            raise RuntimeError("the worker was stopped")

        monkeypatch.setattr(adapter, "create", _cut)
        with pytest.raises(RuntimeError):
            await _mobilize(sessions, case_id)
        assert [t["sync"]["attempted_at"] for t in seen] == [NOW.isoformat()] and seen[0]["key"] == ""
        monkeypatch.setattr(adapter, "create", create)

        for minutes in (1, 6):
            async with sessions() as session:
                await ticket_sync.sync_cases(session, now=NOW + timedelta(minutes=minutes))
                await session.commit()
        async with sessions() as session:
            case = await session.get(CtemCase, case_id)
            assert [(t["key"], t["sync"]["origin"]) for t in case.tickets] == [("ITS-1", "created")]
            assert adapter.created == 1 and len(await _ticket_events(session, case_id)) == 1


@pytest.mark.parametrize("refused", [False, True])
async def test_what_is_written_on_the_case_while_the_tracker_answers_is_kept(
    monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    """#6871: the commit before the creation gives the row lock back, so the case is read again after the answer."""
    adapter = FakeAdapter()
    create = adapter.create
    reference = {"integration": "manual", "key": "CHG-7", "url": None, "status": "open", "at": NOW.isoformat()}
    async with _database() as sessions:
        async with sessions() as session:
            org_id, case_id = await _mobilized_case(session)
        _declare(monkeypatch, org_id, adapter)

        async def _meanwhile(draft: Any) -> Any:
            async with sessions() as other:
                case = await open_cases.locked_case(other, case_id)
                assert case is not None
                case.tickets = [*case.tickets, reference]
                case.state = "resolved"
                await other.commit()
            if refused:
                raise TicketingError("the project refused the ticket", refused=True)
            return await create(draft)

        monkeypatch.setattr(adapter, "create", _meanwhile)
        async with sessions() as session:
            held = await open_cases.locked_case(session, case_id)
            assert held is not None
            await tk.sync_one(session, held, create=True, by_person=True, now=NOW)
            await session.commit()
        async with sessions() as session:
            case = await session.get(CtemCase, case_id)
            assert {t["key"] for t in case.tickets} == {"CHG-7", "" if refused else "ITS-1"}
            assert case.state == "resolved"


async def test_ticket_done_asks_the_retest_once_and_the_case_stays_open(monkeypatch):
    adapter = FakeAdapter()
    async with _database() as sessions:
        async with sessions() as session:
            org_id, case_id = await _mobilized_case(session)
        _declare(monkeypatch, org_id, adapter)
        await _mobilize(sessions, case_id)

        adapter.tickets["ITS-1"] = tk.RemoteTicket(key="ITS-1", url="u", status="done", external_status="Done")
        events = pending_events.PendingEvents()
        for minutes in (5, 10):
            async with sessions() as session:
                await ticket_sync.sync_cases(session, events=events, now=NOW + timedelta(minutes=minutes))
                await session.commit()
        assert [name for name, _data, _id in events.items] == [tk.CASE_RETEST_REQUESTED]

        async with sessions() as session:
            case = await session.get(CtemCase, case_id)
            assert case.state == "remediating"
            assert (case.tickets[0]["status"], case.tickets[0]["sync"]["external_status"]) == ("done", "Done")
            # The case resolves on its re-test: the next pass leaves the done ticket as it is.
            case.state = "resolved"
            await session.commit()
        async with sessions() as session:
            counts = await ticket_sync.sync_cases(session, events=events, now=NOW + timedelta(minutes=15))
            await session.commit()
        assert counts["pushed"] == 0 and len(events.items) == 1


async def test_the_sync_touches_the_declared_organization_only(monkeypatch):
    adapter = FakeAdapter()
    async with _database() as sessions:
        async with sessions() as session:
            org_id, case_id = await _mobilized_case(session)
            _other_org, other_case = await _mobilized_case(session, primary=False)
        _declare(monkeypatch, org_id, adapter)
        await _mobilize(sessions, case_id)
        # The tool refuses a case of another organization than the declared one.
        assert (await _mobilize(sessions, other_case))["connected"] is False
        async with sessions() as session:
            await ticket_sync.sync_cases(session, now=NOW)
            await session.commit()
        assert adapter.created == 1
        async with sessions() as session:
            assert (await session.get(CtemCase, case_id)).tickets
            assert (await session.get(CtemCase, other_case)).tickets in ([], None)


async def test_a_case_leaves_a_shared_ticket_and_the_others_keep_it(monkeypatch):
    """#6692: the cases still following a ticket and those that left it are read from the real rows."""
    from tests import test_ctem_ticket_leave_shared_6692 as shared

    tracker = shared.Tracker("ITS")
    async with _database() as sessions:
        async with sessions() as session:
            org_id, first_id = await _mobilized_case(session)
            others = [shared._case(name, n) for n, name in enumerate(("beta", "gamma"))]
            for case in others:
                case.organization_id = org_id
            session.add_all(others)
            await session.commit()
            other_ids = [case.id for case in others]
        _declare(monkeypatch, org_id, tracker)  # type: ignore[arg-type]
        await _mobilize(sessions, first_id)
        for case_id in other_ids:
            async with sessions() as session:
                case = await session.get(CtemCase, case_id)
                answer = await tk.sync_one(session, case, adopt_url="ITS-1", by_person=True, now=NOW)
                assert answer["action"] == "adopted"
                assert any("is shared" in note for note in answer["notes"])
                await session.commit()

        async with sessions() as session:
            case = await session.get(CtemCase, first_id)
            left = tk.correlation_of(case)
            # The label a release before #6871 wrote for this case.
            tracker.issues["ITS-1"].labels.append(left)
            answer = await tk.sync_one(session, case, recreate=True, by_person=True, now=NOW)
            assert answer["action"] == "created" and answer["ticket"]["key"] == "ITS-2"
            await session.commit()

        issue = tracker.issues["ITS-1"]
        assert issue.status == "open" and left not in issue.labels and str(first_id) not in issue.body
        async with sessions() as session:
            rows = [await session.get(CtemCase, case_id) for case_id in other_ids]
            assert [tk.managed_ticket(row)["key"] for row in rows] == ["ITS-1", "ITS-1"]
            entry = tk.managed_ticket(rows[0])
            assert [case.id for case, _entry in await tk.left_cases(session, rows[0], entry)] == [first_id]
            assert [case.id for case in await tk.linked_cases(session, rows[0], entry)] == [other_ids[1]]


async def test_the_pass_gives_an_open_ticket_the_description_of_its_changed_case(monkeypatch):
    """#6865: one write for the change, recorded on the stored row, and none at the next pass."""
    from tests import test_ctem_ticket_leave_shared_6692 as shared

    tracker = shared.Tracker("ITS")
    async with _database() as sessions:
        async with sessions() as session:
            org_id, case_id = await _mobilized_case(session)
        _declare(monkeypatch, org_id, tracker)  # type: ignore[arg-type]
        await _mobilize(sessions, case_id)
        assert "**Severity:** P1" in tracker.issues["ITS-1"].body
        async with sessions() as session:
            (await session.get(CtemCase, case_id)).severity = "P3"
            await session.commit()
        written: list[str] = []
        write = tracker.rewrite_body

        async def _rewrite(key: str, draft: tk.TicketDraft) -> None:
            written.append(key)
            await write(key, draft)

        monkeypatch.setattr(tracker, "rewrite_body", _rewrite)
        for minutes in (5, 10):
            async with sessions() as session:
                await ticket_sync.sync_cases(session, now=NOW + timedelta(minutes=minutes))
                await session.commit()
        assert written == ["ITS-1"] and "**Severity:** P3" in tracker.issues["ITS-1"].body
        async with sessions() as session:
            sync = (await session.get(CtemCase, case_id)).tickets[0]["sync"]
            assert sync["state"] == "in_sync" and sync["rendered"] and not sync.get("description_outdated")


async def test_the_shown_priority_is_known_only_when_every_open_member_is_a_scored_signal():
    """#6865: read from the stored members, as the page of a case with no severity ranks them."""
    from app.models.ctem_case import CtemCaseIssue
    from app.models.ctem_signal import CtemSignal

    async with _database() as sessions, sessions() as session:
        org_id, case_id = await _mobilized_case(session)
        case = await session.get(CtemCase, case_id)
        # Its one member is an OpenCTI vulnerability: only a reader's own view ranks it.
        assert await store.shown_priority(session, case) == ""
        for row in (await case_merge.members_by_case(session, [case_id]))[case_id]:
            row.open = False
        signal = CtemSignal(
            id=uuid.uuid4(),
            organization_id=org_id,
            trigger_path="new_vulnerability",
            lens="inside",
            source_provider="opencti",
            subject_kind="software",
            subject_ref="cpe:/a:f5:nginx",
            dedupe_key=f"d-{uuid.uuid4().hex[:8]}",
            state="case_opened",
            case_id=case_id,
            recorded_via="listener",
            recorded_by="system",
            evidence={"cvss": 9.8},
        )
        session.add_all(
            [signal, CtemCaseIssue(case_id=case_id, source="signal", external_id=str(signal.id), open=True)]
        )
        await session.flush()
        assert await store.shown_priority(session, case) == "critical"
        signal.evidence = {}
        await session.flush()
        assert await store.shown_priority(session, case) == ""
