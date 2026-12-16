"""A decision answered while its owner has no enabled consumer is flagged, warned and replayed (#3127)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.gate_answered import gate_answered_assignment
from app.services import fleet_health_signals as signals
from app.services import work_item_answer_consumers as consumers

NOW = datetime(2026, 11, 29, 23, 0, tzinfo=UTC)


def _item(key: str = "opencrq:risk-budget-desk:approval:risk-tolerance:x", owner: uuid.UUID | None = None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner_agent_id=owner or uuid.uuid4(),
        created_by_agent_id=None,
        claimed_by_agent_id=None,
        claimed_by_run_id=None,
        correlation_key=key,
        title="Approve the risk tolerance",
        status="open",
        priority="medium",
        user_id=uuid.uuid4(),
        is_company_managed=False,
        workspace_id=uuid.uuid4(),
        blocked_on=None,
        blocked_on_refs=None,
        blocked_reason=None,
        needs_human=None,
        result=None,
    )


def _gate_config(prefix: str) -> dict:
    row = gate_answered_assignment(
        {}, prefixes=(prefix,), inherit_switch_from="x", description="d", apply="Apply it.", answered_only=True
    )
    return row["trigger_config"]


# ── the listener match ─────────────────────────────────────────────────────


def test_a_gate_answered_listener_on_the_key_takes_the_answer():
    item = _item()
    payload = consumers.answered_event_payload(item, previous_status="blocked")
    assert consumers._listener_takes(_gate_config("opencrq:"), payload)


def test_a_listener_on_another_prefix_or_event_does_not_take_it():
    item = _item()
    payload = consumers.answered_event_payload(item, previous_status="blocked")
    assert not consumers._listener_takes(_gate_config("ctem:"), payload)
    assert not consumers._listener_takes({"event": "work_item.note_added"}, payload)


# ── the inbox match: the dispatch's own pickup rule ───────────────────────


def _inbox(owner: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(owner_agent_id=str(owner))


def _patch_inboxes(monkeypatch, inboxes, accepted):
    """Both inbox loaders and ``accepted_by_inbox``; *accepted* maps an inbox to the ids it takes."""
    from app.services import flow_triggers
    from app.services import work_item as work_item_service

    seen: list = []

    async def _accepted(db, inbox, ids):
        seen.append(inbox)
        return set(ids) & accepted.get(id(inbox), set())

    monkeypatch.setattr(work_item_service, "load_assignment_inboxes", AsyncMock(return_value=inboxes))
    monkeypatch.setattr(flow_triggers, "load_flow_work_item_inboxes", AsyncMock(return_value=[]))
    monkeypatch.setattr(work_item_service, "accepted_by_inbox", _accepted)
    return seen


@pytest.mark.asyncio
async def test_an_inbox_its_pickup_rule_rejects_is_no_consumer(monkeypatch):
    item = _item()
    inbox = _inbox(item.owner_agent_id)
    _patch_inboxes(monkeypatch, [inbox], {})
    assert not await consumers._an_inbox_takes(MagicMock(), item, item.owner_agent_id)


@pytest.mark.asyncio
async def test_an_inbox_its_pickup_rule_accepts_is_a_consumer(monkeypatch):
    item = _item()
    inbox = _inbox(item.owner_agent_id)
    _patch_inboxes(monkeypatch, [inbox], {id(inbox): {item.id}})
    assert await consumers._an_inbox_takes(MagicMock(), item, item.owner_agent_id)


@pytest.mark.asyncio
async def test_an_inbox_of_another_queue_is_never_asked(monkeypatch):
    item = _item()
    other = _inbox(uuid.uuid4())
    seen = _patch_inboxes(monkeypatch, [other], {id(other): {item.id}})
    assert not await consumers._an_inbox_takes(MagicMock(), item, item.owner_agent_id)
    assert seen == []


# ── has_answer_consumer ────────────────────────────────────────────────────


def _db(agent, assignments):
    db = MagicMock()
    db.get = AsyncMock(return_value=agent)
    result = MagicMock()
    result.scalars.return_value.all.return_value = assignments
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.fixture
def no_inbox(monkeypatch):
    monkeypatch.setattr(consumers, "_an_inbox_takes", AsyncMock(return_value=False))


@pytest.mark.asyncio
async def test_no_enabled_assignment_is_no_consumer(no_inbox):
    item = _item()
    assert not await consumers.has_answer_consumer(_db(SimpleNamespace(enabled=True), []), item)


@pytest.mark.asyncio
async def test_a_disabled_owner_agent_is_no_consumer(no_inbox):
    item = _item()
    gate = SimpleNamespace(trigger_type="platform_event", trigger_config=_gate_config("opencrq:"))
    assert not await consumers.has_answer_consumer(_db(SimpleNamespace(enabled=False), [gate]), item)


@pytest.mark.asyncio
async def test_an_enabled_gate_answered_listener_is_a_consumer(no_inbox):
    item = _item()
    gate = SimpleNamespace(trigger_type="platform_event", trigger_config=_gate_config("opencrq:"))
    assert await consumers.has_answer_consumer(_db(SimpleNamespace(enabled=True), [gate]), item)


@pytest.mark.asyncio
async def test_an_inbox_that_takes_the_item_is_a_consumer(monkeypatch):
    item = _item()
    monkeypatch.setattr(consumers, "_an_inbox_takes", AsyncMock(return_value=True))
    db = _db(SimpleNamespace(enabled=True), [])
    assert await consumers.has_answer_consumer(db, item)
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_item_no_agent_owns_is_always_consumed():
    item = _item()
    item.owner_agent_id = None
    assert await consumers.has_answer_consumer(MagicMock(), item)


# ── unapplied_answer ───────────────────────────────────────────────────────


def test_a_flagged_answer_is_unapplied_until_replayed():
    flagged = {"answer": {"answered_at": NOW.isoformat(), "unapplied": True}}
    assert consumers.unapplied_answer(flagged) is not None
    replayed = {"answer": {"answered_at": NOW.isoformat(), "replayed_at": NOW.isoformat()}}
    assert consumers.unapplied_answer(replayed) is None


def test_only_the_flag_decides_an_unapplied_answer_5416() -> None:
    # No legacy rule: an answer without the flag is never read as unapplied, moved or not.
    unflagged = {"answer": {"answered_at": NOW.isoformat()}}
    assert consumers.unapplied_answer(unflagged) is None
    assert consumers.unapplied_answer({}) is None
    taken = {"answer": {"answered_at": NOW.isoformat(), "unapplied": False}}
    assert consumers.unapplied_answer(taken) is None
    assert not hasattr(consumers, "_LEGACY_SLACK")


def test_a_consumed_answer_is_a_waiting_answer_until_replayed_5416() -> None:
    taken = {"answer": {"answered_at": NOW.isoformat(), "unapplied": False}}
    assert consumers.waiting_answer(taken) is not None
    assert consumers.waiting_answer({"answer": {"unapplied": True}}) is None
    assert consumers.waiting_answer({"answer": {"answered_at": NOW.isoformat()}}) is None
    assert consumers.waiting_answer({"answer": {"unapplied": False, "replayed_at": NOW.isoformat()}}) is None


@pytest.mark.asyncio
async def test_runs_in_flight_are_read_by_the_item_id_of_their_payload_5416() -> None:
    first, second = uuid.uuid4(), uuid.uuid4()
    db = MagicMock()
    result = MagicMock()
    result.all.return_value = [(str(first),), ("not-an-asked-id",)]
    db.execute = AsyncMock(return_value=result)
    assert await consumers.items_with_runs_in_flight(db, [first, second]) == {first}
    sql = str(db.execute.await_args.args[0])
    assert "assignment_runs.status IN" in sql
    db.execute.reset_mock()
    assert await consumers.items_with_runs_in_flight(db, []) == set()
    db.execute.assert_not_awaited()


# ── the replay after the resume commits ───────────────────────────────────


def test_the_replay_is_scheduled_once_per_agent_for_consumer_triggers_only():
    session = SimpleNamespace(info={})
    db = SimpleNamespace(sync_session=session)
    listened: list[str] = []
    from sqlalchemy import event

    original = event.listen
    try:
        event.listen = lambda target, name, fn: listened.append(name)  # type: ignore[assignment]
        agent = uuid.uuid4()
        consumers.schedule_replay_after_commit(db, SimpleNamespace(trigger_type="schedule", agent_id=agent))
        assert session.info == {}
        consumers.schedule_replay_after_commit(db, SimpleNamespace(trigger_type="platform_event", agent_id=agent))
        consumers.schedule_replay_after_commit(db, SimpleNamespace(trigger_type="work_item", agent_id=agent))
    finally:
        event.listen = original  # type: ignore[assignment]
    assert session.info[consumers._SESSION_KEY] == {agent}
    assert listened == ["after_commit", "after_rollback"]


# ── the fleet health finding ──────────────────────────────────────────────


def test_the_finding_is_a_safe_fix_the_platform_applies_5996() -> None:
    assert signals.FINDING_FIX["answered_decision_unapplied"] == signals.FIX_AUTO
    assert "run of the owner agent" in signals.FINDING_ADVICE["answered_decision_unapplied"]
    assert timedelta(minutes=15) == signals.UNAPPLIED_AFTER
    assert timedelta(minutes=2) == signals.ANSWER_UNAPPLIED_AFTER
    # The queued finding never sends the operator to enable anything (#5416).
    advice = signals.FINDING_ADVICE["answered_decision_queued"]
    assert advice.startswith("Nothing to enable")
    assert "Gate answered listener" not in advice


def _rows_db(rows: list[tuple[uuid.UUID, dict[str, Any]]], *, items: dict[uuid.UUID, Any] | None = None) -> MagicMock:
    db = MagicMock()
    result = MagicMock()
    result.all.return_value = [(wid, payload, NOW - timedelta(minutes=20)) for wid, payload in rows]
    db.execute = AsyncMock(return_value=result)
    db.get = AsyncMock(side_effect=lambda _model, wid: (items or {}).get(wid))
    return db


def _answered(flag: bool | None) -> dict[str, Any]:
    answer: dict[str, Any] = {"answered_at": (NOW - timedelta(minutes=20)).isoformat(), "option": "A"}
    if flag is not None:
        answer["unapplied"] = flag
    return {"answer": answer}


@pytest.mark.asyncio
async def test_an_answer_whose_listener_run_is_queued_is_queued_not_unapplied_5416(monkeypatch: pytest.MonkeyPatch) -> None:
    # Acceptance 1: a Gate answered listener run queued 20 minutes.
    wid = uuid.uuid4()
    monkeypatch.setattr(consumers, "items_with_runs_in_flight", AsyncMock(return_value={wid}))
    consumer = AsyncMock(return_value=False)
    monkeypatch.setattr(consumers, "has_answer_consumer", consumer)
    unapplied, queued = await signals._answered_unapplied(_rows_db([(wid, _answered(False))]), True, NOW)
    assert unapplied == [] and queued == [wid]
    consumer.assert_not_awaited()


@pytest.mark.asyncio
async def test_answers_a_serial_inbox_takes_next_are_queued_5416(monkeypatch: pytest.MonkeyPatch) -> None:
    # Acceptance 2: an enabled serial inbox, five answered items, none started yet.
    ids = [uuid.uuid4() for _ in range(5)]
    items = {wid: _item() for wid in ids}
    monkeypatch.setattr(consumers, "items_with_runs_in_flight", AsyncMock(return_value=set()))
    monkeypatch.setattr(consumers, "has_answer_consumer", AsyncMock(return_value=True))
    db = _rows_db([(wid, _answered(False)) for wid in ids], items=items)
    unapplied, queued = await signals._answered_unapplied(db, True, NOW)
    assert unapplied == [] and queued == ids


@pytest.mark.asyncio
async def test_a_consumer_gone_since_the_answer_with_nothing_in_flight_is_unapplied_5416(monkeypatch: pytest.MonkeyPatch) -> None:
    wid = uuid.uuid4()
    monkeypatch.setattr(consumers, "items_with_runs_in_flight", AsyncMock(return_value=set()))
    monkeypatch.setattr(consumers, "has_answer_consumer", AsyncMock(return_value=False))
    db = _rows_db([(wid, _answered(False))], items={wid: _item()})
    assert await signals._answered_unapplied(db, True, NOW) == ([wid], [])


@pytest.mark.asyncio
async def test_a_flagged_answer_is_unapplied_and_an_unflagged_one_is_not_reported_5416(monkeypatch: pytest.MonkeyPatch) -> None:
    # Acceptance 3: no consumer at answer time, flagged true, reported as before.
    # Acceptance 4 as amended by the brief: no legacy path, an answer without the flag is not reported.
    flagged, unflagged = uuid.uuid4(), uuid.uuid4()
    in_flight = AsyncMock(return_value=set())
    monkeypatch.setattr(consumers, "items_with_runs_in_flight", in_flight)
    db = _rows_db([(flagged, _answered(True)), (unflagged, _answered(None))])
    assert await signals._answered_unapplied(db, True, NOW) == ([flagged], [])
    # Only the owed answer is read for a run in flight (#5996).
    in_flight.assert_awaited_once_with(db, [flagged])


def test_the_queued_finding_names_the_queue_not_missing_automation_5416() -> None:
    queued_id, flagged_id = uuid.uuid4(), uuid.uuid4()
    only_queued = signals.answered_findings([], [queued_id])
    assert [f.kind for f in only_queued] == ["answered_decision_queued"]
    summary = only_queued[0].summary
    assert "owner's queue" in summary and "no enabled automation" not in summary
    both = {f.kind: f for f in signals.answered_findings([flagged_id], [queued_id])}
    assert "no run of their owner is applying them" in both["answered_decision_unapplied"].summary
    assert "2 minutes" in both["answered_decision_unapplied"].summary
    assert signals.answered_findings([], []) == []


# ── an ask sent to an inbox nobody took (#4111) ───────────────────────────


def test_an_inbox_ask_left_unclaimed_past_the_window_is_a_finding() -> None:
    sent = {"_ask": {"via": "inbox", "at": (NOW - timedelta(minutes=20)).isoformat()}}
    at = NOW - timedelta(minutes=20)
    assert signals.ask_left_unclaimed(sent, last_activity_at=at, now=NOW)
    # Something moved on the item since the ask: an inbox took it.
    assert not signals.ask_left_unclaimed(sent, last_activity_at=at + timedelta(minutes=2), now=NOW)
    # Inside the window, or an ask that started a run: no finding.
    assert not signals.ask_left_unclaimed(sent, last_activity_at=at, now=at + timedelta(minutes=5))
    run = {"_ask": {"via": "run", "at": at.isoformat()}}
    assert not signals.ask_left_unclaimed(run, last_activity_at=at, now=NOW)
    assert not signals.ask_left_unclaimed({}, last_activity_at=at, now=NOW)
    assert signals.FINDING_FIX["ask_inbox_unclaimed"] == signals.FIX_OWNER


@pytest.mark.asyncio
async def test_inbox_takes_item_reads_the_owner_inboxes(monkeypatch: pytest.MonkeyPatch) -> None:
    item = _item()
    takes = AsyncMock(return_value=False)
    monkeypatch.setattr(consumers, "_an_inbox_takes", takes)
    assert not await consumers.inbox_takes_item(MagicMock(), item)
    takes.assert_awaited_once()
    item.owner_agent_id = None
    assert not await consumers.inbox_takes_item(MagicMock(), item)
