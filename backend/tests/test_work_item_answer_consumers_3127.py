"""A decision answered while its owner has no enabled consumer is flagged, warned and replayed (#3127)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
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


def test_an_inbox_prefix_narrows_what_it_takes():
    item = _item()
    assert consumers._inbox_takes(SimpleNamespace(correlation_prefix=None), item)
    assert consumers._inbox_takes(SimpleNamespace(correlation_prefix="opencrq:"), item)
    assert not consumers._inbox_takes(SimpleNamespace(correlation_prefix="dev:"), item)


# ── has_answer_consumer ────────────────────────────────────────────────────


def _db(agent, assignments):
    db = MagicMock()
    db.get = AsyncMock(return_value=agent)
    result = MagicMock()
    result.scalars.return_value.all.return_value = assignments
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.mark.asyncio
async def test_no_enabled_assignment_is_no_consumer():
    item = _item()
    assert not await consumers.has_answer_consumer(_db(SimpleNamespace(enabled=True), []), item)


@pytest.mark.asyncio
async def test_a_disabled_owner_agent_is_no_consumer():
    item = _item()
    gate = SimpleNamespace(trigger_type="platform_event", trigger_config=_gate_config("opencrq:"))
    assert not await consumers.has_answer_consumer(_db(SimpleNamespace(enabled=False), [gate]), item)


@pytest.mark.asyncio
async def test_an_enabled_gate_answered_listener_is_a_consumer():
    item = _item()
    gate = SimpleNamespace(trigger_type="platform_event", trigger_config=_gate_config("opencrq:"))
    assert await consumers.has_answer_consumer(_db(SimpleNamespace(enabled=True), [gate]), item)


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


def test_a_legacy_answer_counts_only_when_the_item_did_not_move_since():
    legacy = {"answer": {"answered_at": NOW.isoformat()}}
    assert consumers.unapplied_answer(legacy, last_activity_at=NOW) is not None
    assert consumers.unapplied_answer(legacy, last_activity_at=NOW + timedelta(minutes=2)) is None
    assert consumers.unapplied_answer({}, last_activity_at=NOW) is None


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


def test_the_finding_is_an_owner_fix_with_its_advice():
    assert signals.FINDING_FIX["answered_decision_unapplied"] == signals.FIX_OWNER
    assert "enable" in signals.FINDING_ADVICE["answered_decision_unapplied"]
    assert timedelta(minutes=15) == signals.UNAPPLIED_AFTER
