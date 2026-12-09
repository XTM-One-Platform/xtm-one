"""``assignment.paused``: the platform event of every pause (#4416).

A pause the platform decides by itself (``auth_quarantine``,
``stale_reference``, ``invalid_schedule``) used to reach only the owner's
Activity feed: a fleet orchestrator listening through ``platform_event``
triggers was never told. ``pause_assignment`` now queues the event on the
assignment's session and publishes it after the root commit; a rollback drops
it, a publish failure leaves the pause as it is, and a routine stamp (a copy
born switched off, a seeded row) raises nothing.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from app.models.assignment import Assignment
from app.services import assignment_pause, platform_events

EVENT = "assignment.paused"


class _FakeSession:
    """What the queue and the commit listener read of a session: ``info`` and the nesting."""

    def __init__(self, nested: bool = False) -> None:
        self.info: dict = {}
        self.nested = nested

    def in_nested_transaction(self) -> bool:
        return self.nested


class _Txn:
    def __init__(self, parent=None) -> None:
        self.parent = parent


def _assignment(**extra) -> Assignment:
    values = {
        "id": uuid.uuid4(),
        "name": "Evening review",
        "agent_id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "is_company_managed": False,
        "enabled": True,
    }
    values.update(extra)
    return Assignment(**values)


@pytest.fixture
def session(monkeypatch):
    fake = _FakeSession()
    monkeypatch.setattr("sqlalchemy.orm.object_session", lambda _obj: fake)
    return fake


@pytest.fixture
def published(monkeypatch):
    events: list[tuple[str, dict]] = []

    async def publish(name, data, *, event_id=None):
        events.append((name, dict(data)))
        return event_id

    monkeypatch.setattr(platform_events, "publish", publish)
    return events


async def _drain() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    if assignment_pause._publish_tasks:
        await asyncio.gather(*assignment_pause._publish_tasks)


def _pause(assignment: Assignment, reason: str, **extra) -> None:
    assignment_pause.pause_assignment(
        assignment,
        reason=reason,
        details="Auto-paused for the test.",
        actor_user_id=None,
        actor_label="XTM One - engine",
        event_extra=extra or None,
    )


# -- Catalog -----------------------------------------------------------------------


def test_catalog_lists_the_event_with_its_filter_keys():
    entry = platform_events.PLATFORM_EVENTS[EVENT]
    for key in ("assignment_id", "agent_id", "reason", "system", "provider", "consecutive_failures", "run_id"):
        assert key in entry["filter_keys"]
    assert "auth_quarantine" in entry["description"]
    assert EVENT not in platform_events.PLATFORM_WIDE_EVENTS


# -- Published after the commit ------------------------------------------------------


@pytest.mark.parametrize("reason", ["auth_quarantine", "stale_reference", "invalid_schedule"])
async def test_a_system_pause_raises_one_event_after_the_commit(session, published, reason):
    assignment = _assignment()
    _pause(assignment, reason, provider="microsoft", consecutive_failures=3, run_id="r-1")

    assert published == []  # nothing before the commit
    assignment_pause._after_commit(session)
    await _drain()

    assert [name for name, _ in published] == [EVENT]
    data = published[0][1]
    assert data["reason"] == reason
    assert data["system"] is True
    assert data["assignment_id"] == str(assignment.id)
    assert data["agent_id"] == str(assignment.agent_id)
    assert data["participant_agent_ids"] == [str(assignment.agent_id)]
    assert data["provider"] == "microsoft"
    assert data["consecutive_failures"] == 3
    assert data["run_id"] == "r-1"
    assert data["actor_agent_id"] is None  # the platform raised it, the agent's listeners hear it
    assert data["personal_owner_id"] == str(assignment.user_id)
    assert assignment.enabled is False


async def test_a_savepoint_release_waits_for_the_root_commit(session, published):
    _pause(_assignment(), "auth_quarantine")
    session.nested = True
    assignment_pause._after_commit(session)
    await _drain()
    assert published == []
    session.nested = False
    assignment_pause._after_commit(session)
    await _drain()
    assert len(published) == 1


async def test_an_outer_rollback_drops_the_event(session, published):
    _pause(_assignment(), "stale_reference")
    assignment_pause._after_soft_rollback(session, _Txn(parent=None))
    assignment_pause._after_commit(session)
    await _drain()
    assert published == []


async def test_a_savepoint_rollback_keeps_the_event_of_the_outer_transaction(session, published):
    _pause(_assignment(), "invalid_schedule")
    assignment_pause._after_soft_rollback(session, _Txn(parent=_Txn()))
    assignment_pause._after_commit(session)
    await _drain()
    assert len(published) == 1


@pytest.mark.parametrize("reason", ["created_disabled", "system_seed"])
async def test_a_routine_stamp_raises_nothing(session, published, reason):
    _pause(_assignment(), reason)
    assignment_pause._after_commit(session)
    await _drain()
    assert published == []


async def test_a_person_pause_raises_it_with_system_false(session, published):
    _pause(_assignment(), "user_toggle")
    assignment_pause._after_commit(session)
    await _drain()
    assert published[0][1]["system"] is False


async def test_a_company_managed_assignment_has_no_personal_owner(session, published):
    _pause(_assignment(is_company_managed=True), "auth_quarantine")
    assignment_pause._after_commit(session)
    await _drain()
    assert published[0][1]["personal_owner_id"] is None


async def test_a_publish_failure_leaves_the_assignment_paused(session, monkeypatch):
    async def broken(name, data, *, event_id=None):
        raise RuntimeError("bus down")

    monkeypatch.setattr(platform_events, "publish", broken)
    assignment = _assignment()
    _pause(assignment, "auth_quarantine")
    assignment_pause._after_commit(session)
    for _ in range(5):
        await asyncio.sleep(0)
    if assignment_pause._publish_tasks:
        await asyncio.gather(*assignment_pause._publish_tasks, return_exceptions=True)
    assert assignment.enabled is False
    assert assignment.paused_reason == "auth_quarantine"


def test_a_queue_failure_never_breaks_the_pause(monkeypatch):
    def boom(_obj):
        raise RuntimeError("no session state")

    monkeypatch.setattr("sqlalchemy.orm.object_session", boom)
    assignment = _assignment()
    _pause(assignment, "auth_quarantine")
    assert assignment.enabled is False


def test_an_unsaved_row_queues_nothing(session):
    _pause(_assignment(id=None), "auth_quarantine")
    assert session.info == {}


# -- Delivery: the fleet's orchestrator hears it ---------------------------------------


def _subscription(**extra) -> platform_events.Subscription:
    base = {
        "assignment_id": uuid.uuid4(),
        "agent_id": uuid.uuid4(),
        "events": (EVENT,),
        "filter": {},
        "scope_all": False,
    }
    base.update(extra)
    return platform_events.Subscription(**base)


def _payload(assignment: Assignment, reason: str) -> dict:
    data = assignment_pause.paused_event_data(assignment)
    return {**data, "reason": reason, "system": reason in assignment_pause.SYSTEM_REASONS, "event": EVENT}


def test_the_orchestrator_of_the_members_fleet_takes_a_quarantine():
    member = _assignment(paused_reason="auth_quarantine")
    orchestrator = _subscription(
        user_id=member.user_id,
        filter={"reason": "auth_quarantine"},
        fleet_agent_ids=frozenset({str(member.agent_id)}),
    )
    assert platform_events.mismatch_reason(orchestrator, EVENT, _payload(member, "auth_quarantine")) is None
    assert platform_events.mismatch_reason(orchestrator, EVENT, _payload(member, "user_toggle")) is not None


def test_an_agent_outside_the_fleet_does_not_hear_it():
    member = _assignment(paused_reason="auth_quarantine")
    stranger = _subscription(user_id=member.user_id, fleet_agent_ids=frozenset({str(uuid.uuid4())}))
    assert platform_events.mismatch_reason(stranger, EVENT, _payload(member, "auth_quarantine")) is not None


def test_another_owners_assignment_does_not_hear_a_personal_pause():
    member = _assignment(paused_reason="auth_quarantine")
    other = _subscription(user_id=uuid.uuid4(), fleet_agent_ids=frozenset({str(member.agent_id)}))
    assert platform_events.mismatch_reason(other, EVENT, _payload(member, "auth_quarantine")) is not None


def test_a_system_true_filter_skips_a_person_pause():
    member = _assignment(paused_reason="user_toggle")
    watcher = _subscription(
        user_id=member.user_id,
        filter={"system": True},
        fleet_agent_ids=frozenset({str(member.agent_id)}),
    )
    assert platform_events.mismatch_reason(watcher, EVENT, _payload(member, "user_toggle")) is not None
    assert platform_events.mismatch_reason(watcher, EVENT, _payload(member, "stale_reference")) is None
