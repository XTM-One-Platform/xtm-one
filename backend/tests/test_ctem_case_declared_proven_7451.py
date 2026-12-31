# SPDX-License-Identifier: Apache-2.0

"""#7451: a declared host never closes a case whose exposure a check proved, nor cancels its open decision."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_drift_declared as drift
from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import case_topics, decision_route
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import case_history, pending_events, stale_decisions
from app.services.ctem.signals.case_link import SIGNAL_SOURCE
from tests.test_ctem_case_drift_declared_4026 import HOST, NOW, _asset, _database, _drift_case, _index, _org
from tests.test_ctem_case_rescope_surface_drift_4201 import _drift, _host_signal

SEEN = NOW - timedelta(days=2)


def _check(result: str, *, hours_ago: float, ref: str = "scan-1", **kw: Any) -> dict[str, Any]:
    at = (NOW - timedelta(hours=hours_ago)).isoformat()
    return {"provider": "scanner", "kind": "validation", "ref": ref, "result": result, "at": at, **kw}


def _read(evidence: Any, *validations: dict[str, Any], seen_at: Any = SEEN) -> drift.Exposure:
    return drift.current_exposure(evidence, seen_at=seen_at, now=NOW, validations=list(validations))


# ── the rule, pure ──────────────────────────────────────────────────────


def test_a_failed_check_proves_a_drift_that_records_no_port() -> None:
    seen = _read({"ips": ["203.0.113.35"]}, _check("failed", hours_ago=3, conclusive=True, open_ports=["8443/tcp"]))
    assert (seen.state, seen.exposure, seen.source) == (drift.EXPOSED, (), "validation")
    assert "scan-1" in seen.line and seen.line.endswith("shows it exposed on 8443/tcp")


@pytest.mark.parametrize("newer", [{"result": "inconclusive", "conclusive": False}, {"result": "pending"}])
@pytest.mark.parametrize("ports", [[], ["8443/tcp"]])
def test_an_inconclusive_check_never_hides_the_proof(newer: dict[str, Any], ports: list[str]) -> None:
    # The drift with a port is older than the window: without the proof it would end aged.
    old = NOW - timedelta(days=30)
    checks = [_check("failed", hours_ago=3), {**_check("", hours_ago=1, ref="scan-2"), **newer}]
    assert _read({"ports": ports}, *checks, seen_at=old).state == drift.EXPOSED


def test_a_later_sighting_ends_the_proof_only_of_a_drift_that_records_ports() -> None:
    failed = _check("failed", hours_ago=3)
    now_seen = NOW - timedelta(hours=1)
    assert _read({}, failed, seen_at=now_seen).state == drift.EXPOSED
    # #4300 unchanged: the later sighting is the evidence, not the older check.
    assert _read({"ports": ["8443/tcp"]}, failed, seen_at=now_seen).source == "drift"


def test_a_newer_pass_ends_the_proof() -> None:
    failed, passed = _check("failed", hours_ago=3), _check("passed", hours_ago=1, ref="scan-2")
    assert _read({}, failed, passed).state == drift.QUIET
    assert _read({}, passed).state == drift.QUIET
    assert _read({"ports": ["8443/tcp"]}, failed, passed).state == drift.GONE
    # A pass kept without closing the case, for a device it left exposed (#7279), ends nothing.
    held = {**passed, "left_open": {"devices": ["other"], "count": 1, "held": True}}
    assert _read({}, failed, held).state == drift.EXPOSED


def test_the_rescope_verdict_names_the_check_when_no_port_is_recorded() -> None:
    asset = SimpleNamespace(name=HOST, external_id="", fqdn="", ip=[], hostname="", source="intune", owner="")
    signal = _host_signal(HOST)
    signal.evidence = {"ports": []}
    verdict = rescope.decide_member(
        signal,
        records={},
        sync_ids=set(),
        hosts={},
        now=NOW,
        stale_days=14,
        drift=_drift(asset),
        validations=[_check("failed", hours_ago=3)],
    )
    assert verdict.holds and verdict.reason == rescope.DECLARED_BUT_EXPOSED
    assert "answers on" not in verdict.evidence and "validation scan-1" in verdict.evidence


def test_the_title_of_an_exposure_with_no_port_ends_at_the_record() -> None:
    assert drift.exposed_title(HOST, {"name": "vm"}, []) == f"Exposure of a declared host: {HOST} (record vm)"


# ── the sweep and its gate, on PostgreSQL ───────────────────────────────


def _world(monkeypatch: pytest.MonkeyPatch, *, waits: bool = False, matched: str = HOST) -> None:
    """*HOST* is declared; the fleet's level lets the gate wait or not. The gate itself is the real one."""

    async def index(_db: object, _org: object) -> Any:
        return _index(_asset(matched))

    async def level(_db: object, _case: object, _gate: object = None) -> bool:
        return waits

    monkeypatch.setattr(drift, "declared_index", index)
    monkeypatch.setattr(retire, "autonomy_waits", level)


async def _case(session: Any, *validations: dict[str, Any], org: uuid.UUID | None = None) -> CtemCase:
    case, signal = await _drift_case(session, org or await _org(session))
    signal.first_seen_at = signal.last_seen_at = SEEN
    # Several cases on one host: each its own signal.
    signal.dedupe_key = f"surface_drift:attack_surface:{case.id}:new_host"
    case.validations = list(validations)
    await session.flush()
    return case


def _card(case_id: uuid.UUID, prefix: str = "ctem:remediation:", **kw: Any) -> WorkItem:
    ask = {
        "question": "Close the exposure of this host?",
        "context": "The expected loss is unknown.",
        "options": [{"key": "A", "label": "Close the port"}, {"key": "B", "label": "Accept"}],
        "recommendation": "A",
    }
    fields = {"status": "blocked", "needs_human": True, "ask": ask, "payload": {}, **kw}
    return WorkItem(title="Decide", correlation_key=f"{prefix}{case_id}", **fields)


async def _close_as_before(
    session: Any, case: CtemCase, *, hours_ago: float, accepted_by: str = "", by: str = SYSTEM_ACTOR
) -> None:
    """The close the sweep made before the fix; *accepted_by*: a person accepted it on the card."""
    at = NOW - timedelta(hours=hours_ago)
    member = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalar_one()
    member.open = False
    issue = f"{SIGNAL_SOURCE}:{member.external_id}"
    session.add(case_events.case_event(case.id, by, "issue_closed", at, issue=issue, evidence=drift.DECLARED_SINCE))
    if accepted_by:
        reason = f"{retire.CLOSE_ACCEPTED_LEAD}{accepted_by} on ctem:remediation:{case.id}"
        session.add(
            case_events.case_event(case.id, SYSTEM_ACTOR, "note", at, reason=reason, evidence=drift.DECLARED_SINCE)
        )
    session.add(case_history.transition(case, "resolved", at, evidence=drift.DECLARED_SINCE, actor=by))
    case.resolution_kind = drift.RESOLUTION
    case.title = drift.declared_title(HOST, {"name": HOST, "source": "openaev"})


async def _held(session: Any, case_id: uuid.UUID) -> bool:
    case = await session.get(CtemCase, case_id)
    assert case is not None
    return await retire._gate_holds(session, case)


async def _events(session: Any, case_id: uuid.UUID, *where: Any) -> list[CtemCaseEvent]:
    query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id, *where)
    return list((await session.execute(query)).scalars().all())


async def _sweep(sessions: Any, times: int = 1) -> list[str]:
    names: list[str] = []
    for _ in range(times):
        async with sessions() as session:
            events = pending_events.PendingEvents()
            await drift.close_declared_drift_cases(session, events=events, now=NOW)
            await session.commit()
            names += [name for name, _, _ in events.items]
    return names


@pytest.mark.integration
async def test_a_proven_case_stays_open_with_its_title_and_one_note(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch)
    async with _database() as sessions:
        async with sessions() as session:
            case = await _case(session, _check("failed", hours_ago=3, conclusive=True))
            title, case_id = case.title, case.id
            await session.commit()
        assert await _sweep(sessions, 2) == []
        async with sessions() as session:
            kept = await session.get(CtemCase, case_id)
            assert kept is not None and kept.state == "waiting_decision" and kept.title == title
            notes = await _events(session, case_id, CtemCaseEvent.evidence == drift.EXPOSED_EVIDENCE)
            assert len(notes) == 1
            assert "validation scan-1" in str(notes[0].reason) and "answers on" not in str(notes[0].reason)


@pytest.mark.integration
@pytest.mark.parametrize("prefix", decision_route.CASE_GATE_PREFIXES)
async def test_an_open_decision_holds_the_close_at_a_level_that_does_not_wait(
    monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    _world(monkeypatch, waits=False)
    async with _database() as sessions:
        async with sessions() as session:
            case = await _case(session)
            card = _card(case.id, prefix)
            session.add(card)
            await session.commit()
            ids = (case.id, card.id)
        assert await _sweep(sessions) == []
        async with sessions() as session:
            kept, item = await session.get(CtemCase, ids[0]), await session.get(WorkItem, ids[1])
            assert kept is not None and kept.state == "waiting_decision"
            assert item is not None and item.status == "blocked" and item.needs_human is True
            assert (item.payload or {})[retire.PROPOSED_CLOSE_PAYLOAD]["evidence"] == drift.DECLARED_SINCE


@pytest.mark.integration
async def test_only_a_card_a_person_can_answer_as_a_decision_holds_at_that_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, waits=False)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            cases = {name: await _case(session, org=org) for name in ("none", "evidence", "ended", "waiting")}
            groups = {
                "ended": WorkItem(title="Group", correlation_key="ctem:group:a", status="cancelled"),
                "waiting": WorkItem(title="Group", correlation_key="ctem:group:b", status="blocked", needs_human=True),
            }
            session.add_all(groups.values())
            await session.flush()
            session.add(_card(cases["evidence"].id, "ctem:evidence:"))
            for name, group in groups.items():
                reason = f"{stale_decisions.GROUPED_REASON_LEAD}{group.id}"
                session.add(_card(cases[name].id, "ctem:validation:", needs_human=None, blocked_reason=reason))
            await session.commit()
            ids = {name: c.id for name, c in cases.items()}
        async with sessions() as session:
            held = {name: await _held(session, case_id) for name, case_id in ids.items()}
            assert held == {"none": False, "evidence": False, "ended": False, "waiting": True}
        # At a level that waits, every open card holds as before.
        _world(monkeypatch, waits=True)
        async with sessions() as session:
            for name, case_id in ids.items():
                assert await _held(session, case_id) is (name != "none")


@pytest.mark.integration
async def test_a_case_closed_over_a_proof_reopens_once_and_stays_open(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, waits=False)
    async with _database() as sessions:
        async with sessions() as session:
            # The inconclusive check recorded since the proof does not hide it here either.
            case = await _case(
                session,
                _check("failed", hours_ago=5),
                _check("inconclusive", hours_ago=2, ref="scan-2", conclusive=False),
            )
            await _close_as_before(session, case, hours_ago=4)
            await session.commit()
            case_id = case.id
        # The next sweeps run before the loop filed a decision again: none closes it in between.
        assert await _sweep(sessions, 3) == [case_topics.CASE_REOPENED]
        async with sessions() as session:
            done = await session.get(CtemCase, case_id)
            assert done is not None and done.state in OPEN_STATES and done.resolution_kind is None
            assert done.title == f"Exposure of a declared host: {HOST} (record {HOST})"
            reopened = CtemCaseEvent.reason == drift.PROVEN_REOPEN_REASON
            assert {e.kind for e in await _events(session, case_id, reopened)} == {"state", "issue_reopened"}
            assert len(await _events(session, case_id, reopened, CtemCaseEvent.kind == "state")) == 1
            issues = select(CtemCaseIssue.open).where(CtemCaseIssue.case_id == case_id)
            assert (await session.execute(issues)).scalar_one() is True


@pytest.mark.integration
async def test_the_reopen_leaves_what_a_pass_or_a_person_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch)
    failed = _check("failed", hours_ago=5)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            passed = await _case(session, failed, _check("passed", hours_ago=1, ref="scan-2"), org=org)
            await _close_as_before(session, passed, hours_ago=4)
            accepted = await _case(session, failed, org=org)
            await _close_as_before(session, accepted, hours_ago=4, accepted_by="Ana")
            person = await _case(session, failed, org=org)
            await _close_as_before(session, person, hours_ago=4)
            # A person reopened it, then closed it.
            session.add(case_history.transition(person, "analyzing", NOW - timedelta(hours=3), actor="u-1"))
            session.add(case_history.transition(person, "resolved", NOW - timedelta(hours=2), actor="u-1"))
            quiet = await _case(session, org=org)
            await _close_as_before(session, quiet, hours_ago=4)
            await session.commit()
            ids = [c.id for c in (passed, accepted, person, quiet)]
        assert await _sweep(sessions, 2) == []
        async with sessions() as session:
            notes = []
            for case_id in ids:
                case = await session.get(CtemCase, case_id)
                assert case is not None and case.state == "resolved"
                notes.append(len(await _events(session, case_id, CtemCaseEvent.reason == drift.NOT_REOPENED_NOTE)))
            # Read once and noted, so it leaves the batch; the others are never read.
            assert notes == [1, 0, 0, 0]


@pytest.mark.integration
async def test_a_close_kept_before_the_checks_were_read_is_read_once_more(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch)
    monkeypatch.setattr(drift, "HEAL_BATCH", 1)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            # Quiet closes are never read, so they do not crowd a batch of one.
            for _ in range(3):
                await _close_as_before(session, await _case(session, org=org), hours_ago=4)
            case = await _case(session, _check("failed", hours_ago=5), org=org)
            await _close_as_before(session, case, hours_ago=4)
            at, old = NOW - timedelta(hours=3), f"{drift.NOT_REOPENED} (#4300)"
            session.add(
                case_events.case_event(case.id, SYSTEM_ACTOR, "note", at, reason=old, evidence=drift.NOT_REOPENED)
            )
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await drift.reopen_exposed_declared_cases(session, now=NOW) == 1
            await session.commit()
            done = await session.get(CtemCase, case_id)
            assert done is not None and done.state in OPEN_STATES
