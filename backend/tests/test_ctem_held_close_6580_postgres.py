# SPDX-License-Identifier: Apache-2.0

"""#6580 on PostgreSQL: a close held because a signal joined the case is said, re-checked and never repeated.

The production case: two signals of one repository entry on a case waiting for a decision, then two more of
another entry (another branch) with the same GHSA id, package, repository and file. The later pair must not
fold into the first; a true repeat (same entry, another issue id) folds and leaves the decision alone.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import app.services.work_item as wi_service
from app.integrations.providers.aikido.deliveries import signal as _aikido_signal
from app.models.assignment import Assignment, AssignmentRun
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from app.models.work_item import WorkItem
from app.services import decision_router
from app.services.channel_notices import notice
from app.services.company_managed_writes import person_writer
from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
from app.services.ctem.cases import (
    case_open,
    case_publish,
    decision_group_cards,
    decision_recheck,
    member_close,
    member_reopen,
)
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.decisions import decision_groups as groups
from app.services.ctem.decisions import decision_retarget as retarget
from app.services.ctem.scoping import advisory_members, loop_requests, pending_events, stale_decisions
from app.services.decision_cards import held_answer_key
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_work_item_waiting_for_person_postgres import _row
from tests.test_work_item_workspace_scope_postgres import _make_agent, _make_user, _pointed_at_db

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
ENTRY_A, ENTRY_B = "code_repo_id:2936383", "code_repo_id:2169024"
GHSA_1, GHSA_2, GHSA_3 = "GHSA-aaaa-bbbb-cccc", "GHSA-dddd-eeee-ffff", "GHSA-gggg-hhhh-jjjj"
CVE = "CVE-2026-1000"
CLOSE = "close_not_relevant"


def _ask(close: str = CLOSE) -> dict[str, Any]:
    return {
        "question": "Close as not relevant?",
        "options": [{"key": "approve", "label": "Approve"}, {"key": close, "label": "Close not relevant"}],
        "recommendation": "approve",
    }


def _database() -> Any:
    return scratch_database("ctemheldclose", tables=ALL_TABLES, extensions=("vector",))


def _signal(org: uuid.UUID, issue: str, *, ghsa: str = GHSA_1, entry: str | None = ENTRY_A) -> CtemSignal:
    seen = NOW - timedelta(days=1)
    evidence: dict[str, Any] = {
        "cve_id": ghsa,
        "affected_package": "lodash",
        "affected_file": "yarn.lock",
        "code_repo_name": "acme/portal",
        "installed_version": "4.17.20",
    }
    if entry:
        evidence[advisory_members.SOURCE_ENTRY_EVIDENCE] = entry
    return CtemSignal(
        id=uuid.uuid4(),
        organization_id=org,
        trigger_path="code_flaw",
        lens="inside",
        source_provider="aikido",
        source_external_id=issue,
        subject_kind="code",
        subject_ref=ghsa,
        dedupe_key=f"code_flaw:aikido:{issue}",
        evidence=evidence,
        state="confirmed",
        decision={"outcome": "case", "reconcile": {"assets": ["acme/portal"]}},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=seen,
        last_seen_at=seen,
        observed_at=seen,
        seen_count=1,
    )


async def _case(session: Any, *members: CtemSignal, state: str = "waiting_decision") -> CtemCase:
    org = members[0].organization_id
    session.add(Organization(id=org, name="Org", role="primary"))
    await session.flush()
    case = CtemCase(organization_id=org, title="Upgrade", remediation_kind="upgrade", keys=["k"], state=state)
    session.add(case)
    await session.flush()
    for signal in members:
        signal.case_id, signal.state = case.id, "case_opened"
        session.add(signal)
        await session.flush()
        session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    await session.flush()
    return case


async def _decision(session: Any, case: CtemCase, **kw: Any) -> tuple[Any, WorkItem]:
    person = await _make_user(session, email="person@example.com")
    agent = await _make_agent(session)
    values: dict[str, Any] = {
        "title": "Decide",
        "owner_agent_id": agent.id,
        "status": "blocked",
        "needs_human": True,
        "blocked_reason": "close?",
        "ask": _ask(),
        "description": "brief",
        "correlation_key": f"ctem:mobilize:{case.id}",
        "payload": {},
    }
    item = _row(person, **{**values, **kw})
    item.created_at = NOW - timedelta(hours=2)
    session.add(item)
    await session.flush()
    return person, item


def _held(*signals: str) -> dict[str, Any]:
    return {stale_decisions.STALE_EVIDENCE_KEY: True, stale_decisions.JOINED_SIGNALS_KEY: list(signals)}


async def _rows(session: Any, case_id: uuid.UUID, kind: str) -> int:
    query = select(func.count(CtemCaseEvent.id)).where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == kind)
    return int(await session.scalar(query) or 0)


@pytest.fixture(autouse=True)
def published(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    from app.services.ctem.scoping import opening_pause

    async def on(*_a: Any, **_k: Any) -> bool:
        return True

    seen: list[Any] = []

    async def publish(events: Any) -> int:
        seen.append(events)
        return 0

    monkeypatch.setattr(opening_pause, "is_on", on)
    monkeypatch.setattr(case_publish, "publish_pending", publish)
    return seen


def test_the_entry_the_source_names_is_part_of_the_identity() -> None:
    org = uuid.uuid4()
    first = _signal(org, "1")
    assert advisory_members.join_identity(first) == advisory_members.join_identity(_signal(org, "2"))
    assert advisory_members.join_identity(first) != advisory_members.join_identity(_signal(org, "3", entry=ENTRY_B)), (
        "another branch"
    )
    assert advisory_members.join_identity(_signal(org, "4", entry=None)) is None, "an unknown entry is never identical"
    assert advisory_members.join_identity(first) != advisory_members.join_identity(_signal(org, "5", ghsa=GHSA_2))
    assert advisory_members.member_identity(first) is None, "the boot repair never folds an advisory"
    with_cve = _signal(org, "6", ghsa=CVE)
    assert advisory_members.member_identity(with_cve) is not None
    assert advisory_members.join_identity(with_cve) == advisory_members.member_identity(with_cve)


def test_the_listener_records_the_entry_of_a_delivery() -> None:
    row: Any = SimpleNamespace(object_types=())
    payload = {"event_type": "issue.open.created", "payload": {"issue_id": 7, "code_repo_id": 2169024}}
    out = _aikido_signal(row, payload)
    assert out is not None and out["evidence"][advisory_members.SOURCE_ENTRY_EVIDENCE] == ENTRY_B


async def test_a_repeat_folds_and_a_burst_from_another_branch_asks_the_loop_once() -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        first, second = _signal(org, "1"), _signal(org, "2", ghsa=GHSA_2)
        case = await _case(session, first, second)
        _, item = await _decision(session, case)
        events = pending_events.PendingEvents()

        async def join(signal: CtemSignal, at: datetime) -> None:
            session.add(signal)
            await session.flush()
            assert await case_open.join_case(session, signal, case, events=events, now=at)

        repeat = _signal(org, "3")
        await join(repeat, NOW)
        assert (repeat.decision or {})[advisory_members.FOLDED_INTO] == f"signal:{first.id}"
        assert item.payload == {} and events.items == []
        assert await _rows(session, case.id, "loop_requested") == 0

        late = [_signal(org, "4", entry=ENTRY_B), _signal(org, "5", ghsa=GHSA_2, entry=ENTRY_B)]
        for n, signal in enumerate(late):
            await join(signal, NOW + timedelta(seconds=1.4 * n))
            assert advisory_members.FOLDED_INTO not in (signal.decision or {})
        assert item.payload[stale_decisions.JOINED_SIGNALS_KEY] == [str(s.id) for s in late]
        assert [name for name, *_ in events.items] == [loop_requests.CASE_RESCOPE_REQUESTED]
        assert await _rows(session, case.id, "loop_requested") == 1

        await join(_signal(org, "6", ghsa=GHSA_3), NOW + timedelta(minutes=5))
        assert await _rows(session, case.id, "loop_requested") == 2, "a join after the burst asks again"


async def test_the_same_close_sent_five_times_is_held_once(published: list[Any]) -> None:
    org = uuid.uuid4()
    async with _database() as db:
        async with db.sessions() as session:
            case = await _case(session, _signal(org, "1"))
            person, item = await _decision(session, case, payload=_held("s1", "s2"))
            await session.commit()
            case_id, item_id, user_id = case.id, str(item.id), str(person.id)
        writer = person_writer(is_admin=False)
        async with _pointed_at_db(db.sessions):
            for _ in range(5):
                view = await wi_service.answer_work_item(item_id, user_id=user_id, option=CLOSE, writer=writer)
                assert view is not None and view["needs_human"] is True
                assert (view["answer_warning"], view["answer_warning_count"]) == ("stale_evidence", 2)
                assert view["description"].count("ANSWERED") == 1
        async with db.sessions() as session:
            assert await _rows(session, case_id, "loop_requested") == 1
        assert len(published) == 1


@pytest.mark.parametrize(
    ("warning", "key"),
    [
        ("stale_evidence", "card_answer_held_stale_evidence"),
        ("stale_target", "card_answer_held"),
        ("rescope_requested", "card_answer_held_rescope_requested"),
        (None, None),
    ],
)
def test_every_chat_card_words_a_held_answer_as_not_applied(warning: str | None, key: str | None) -> None:
    result = {"status": "blocked", **({"answer_warning": warning} if warning else {})}
    assert held_answer_key(result) == key
    for language in ("en", "es", "fr", "ja") if key else ():
        assert notice(str(key), language) not in (key, notice("card_answer_sent", language))


async def test_the_router_and_the_card_reads_carry_the_held_answer() -> None:
    org = uuid.uuid4()
    async with _database() as db:
        async with db.sessions() as session:
            case = await _case(session, _signal(org, "1"))
            person, item = await _decision(session, case, payload=_held("s1", "s2"))
            await session.commit()
            item_id = item.id
        async with _pointed_at_db(db.sessions), db.sessions() as session:
            result = await decision_router.answer_decision(session, f"work_item:{item_id}", person, option=CLOSE)
            assert (result["answer_warning"], result["answer_warning_count"]) == ("stale_evidence", 2)
        async with db.sessions() as session:
            stored = await session.get(WorkItem, item_id)
            assert stored is not None
            held = retarget.held_answer(stored.payload)
            assert held is not None and held["answered_at"]
            assert (held["reason"], held["label"], held["joined"]) == ("stale_evidence", "Close not relevant", 2)
            assert retarget.held_answer(_held("s1")) is None, "flagged, not answered"


async def test_a_grouped_close_a_signal_holds_says_why_and_runs_the_case() -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        case = await _case(session, _signal(org, "1"))
        _, item = await _decision(session, case, ask=_ask("reject"), payload=_held("s1"))
        group: Any = SimpleNamespace(
            id=uuid.uuid4(),
            payload={"group": {"members": [{"item_id": str(item.id), "case_id": str(case.id)}]}},
            waits_for_user_id=None,
            waits_for_group_ids=None,
        )
        reruns: list[Any] = []
        out = await groups.fan_out(
            session,
            group,
            option=decision_group_cards.DECLINE_ALL,
            answer={"answered_by": "Ada"},
            note="n",
            reruns=reruns,
        )
        assert out == ([], False)
        assert item.needs_human is True and "s1 joined the case" in (item.description or "").splitlines()[0]
        stored = (item.payload or {})["answer"]
        assert stored["option"] == "reject" and stored["answered_by"] == "Ada"
        assert stored[decision_recheck.NOT_APPLIED_KEY] == retarget.NOT_APPLIED_EVIDENCE
        assert [name for name, *_ in reruns[0].items] == [loop_requests.CASE_RESCOPE_REQUESTED]
        assert case.state == "analyzing"


@pytest.mark.parametrize("advisory", [GHSA_1, CVE])
async def test_a_member_closes_only_once_every_folded_signal_closed_at_source(advisory: str) -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        case = await _case(session, _signal(org, "1", ghsa=advisory), state="analyzing")
        repeat = _signal(org, "2", ghsa=advisory)
        session.add(repeat)
        await session.flush()
        assert await case_open.join_case(session, repeat, case, now=NOW)
        assert advisory_members.FOLDED_INTO in (repeat.decision or {})

        async def close(issue: str) -> int:
            return await member_close.close_signal_members(
                session, organization_id=org, provider="aikido", external_id=issue, now=NOW
            )

        assert await close("1") == 0 and case.state == "analyzing", "the folded finding is still open at source"
        assert await close("1") == 0
        assert await _rows(session, case.id, "note") == 1, "a replayed close writes nothing"
        assert await close("2") == 1 and case.state == "resolved"
        reopened = await member_reopen.reopen_signal_members(
            session, organization_id=org, provider="aikido", external_id="2", now=NOW + timedelta(minutes=1)
        )
        assert reopened == 1 and case.state != "resolved"


@pytest.mark.parametrize(("states", "closed"), [(("fixed",), 1), (("open",), 0), (("fixed", "open"), 0), ((), 0)])
async def test_a_folded_signal_closed_before_the_mark_existed_is_read_from_its_finding(
    states: tuple[str, ...], closed: int
) -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        case = await _case(session, _signal(org, "1", ghsa=CVE), state="analyzing")
        repeat = _signal(org, "2", ghsa=CVE)
        session.add(repeat)
        await session.flush()
        assert await case_open.join_case(session, repeat, case, now=NOW)
        assert CLOSED_AT_SOURCE not in (repeat.decision or {})
        for n, state in enumerate(states):
            session.add(
                ExposureFinding(
                    organization_id=org,
                    source_provider="aikido",
                    asset_key=f"acme/portal-{n}",
                    finding_key=CVE,
                    kind="vulnerability",
                    state=state,
                    external_id="2",
                )
            )
        await session.flush()
        assert (
            await member_close.close_signal_members(
                session, organization_id=org, provider="aikido", external_id="1", now=NOW
            )
            == closed
        )


async def test_the_stall_sweep_raises_a_case_whose_only_decision_a_signal_outdated() -> None:
    org = uuid.uuid4()
    async with _database() as db, db.sessions() as session:
        case = await _case(session, _signal(org, "1"))
        case.updated_at = NOW - timedelta(days=10)
        _, item = await _decision(session, case)
        assert await stall.sweep_stalled(session, events=None, now=NOW) == 0, "a person is asked"
        item.payload = _held("s1")
        await session.flush()
        assert await stall.sweep_stalled(session, events=None, now=NOW) == 1


async def test_a_signal_that_joined_during_the_run_outdates_the_decision_it_files() -> None:
    org = uuid.uuid4()
    async with _database() as db:
        async with db.sessions() as session:
            case = await _case(session, _signal(org, "1"))
            person, item = await _decision(session, case)
            assignment = Assignment(
                agent_id=item.owner_agent_id, user_id=person.id, name="Loop", prompt="x", trigger_type="manual"
            )
            session.add(assignment)
            await session.flush()
            started = NOW - timedelta(minutes=30)
            run = AssignmentRun(
                assignment_id=assignment.id, agent_id=item.owner_agent_id, status="running", started_at=started
            )
            session.add(run)
            await session.flush()
            item.origin_run_id = run.id
            before, during, only_held = (str(uuid.uuid4()) for _ in range(3))
            for signal, minutes, to_value in ((before, 40, None), (during, 10, None), (only_held, 5, "held_closed")):
                session.add(
                    CtemCaseEvent(
                        case_id=case.id,
                        actor="system",
                        kind="signal",
                        at=NOW - timedelta(minutes=minutes),
                        to_value=to_value,
                        issue=f"signal:{signal}",
                    )
                )
            await session.commit()
            case_id, item_id = case.id, item.id
        async with _pointed_at_db(db.sessions):
            key = f"ctem:mobilize:{case_id}"
            assert await retarget.flag_joined_during_run(str(item_id), "dev:other") == [], "no case, no read"
            assert await retarget.flag_joined_during_run(str(item_id), key) == [during]
            assert await retarget.flag_joined_during_run(str(item_id), key) == [], "a decision naming it is left alone"
        async with db.sessions() as session:
            stored = await session.get(WorkItem, item_id)
            assert stored is not None and (stored.payload or {})[stale_decisions.JOINED_SIGNALS_KEY] == [during]
            assert await _rows(session, case_id, "loop_requested") == 1
