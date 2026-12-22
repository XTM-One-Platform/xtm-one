"""A person's answer on a decision card is always applied (#5996).

When no listener or inbox of the owner takes the answered reopen, the platform
starts a run of the owner agent for the item itself, as the person who
answered; only an owner that cannot run (disabled, or its account deactivated)
leaves it waiting, said by name; a consumer that appears later replays it once;
the fleet health finding fires within minutes and its safe fix applies it.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import fleet_health_signals as signals
from app.services import work_item_answer_consumers as consumers

NOW = datetime(2026, 12, 16, 22, 0, tzinfo=UTC)


def _item(answer: dict[str, Any] | None, *, owner: uuid.UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner_agent_id=owner or uuid.uuid4(),
        claimed_by_agent_id=None,
        correlation_key="office:decision:x",
        status="open",
        user_id=uuid.uuid4(),
        payload={"answer": answer} if answer is not None else {},
        description="ANSWERED by Sam: [A] Go",
        last_activity_at=NOW,
    )


class _Result:
    def __init__(self, rows: list[Any] | None = None, one: Any = None) -> None:
        self._rows = rows or []
        self._one = one

    def all(self) -> list[Any]:
        return self._rows

    def scalar_one_or_none(self) -> Any:
        return self._one


class _Db:
    """The session apply_unapplied_answers opens: the scan, then each item locked."""

    def __init__(self, items: list[SimpleNamespace], agent: Any) -> None:
        self.items = items
        self.agent = agent
        self.calls = 0
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, _query: Any) -> _Result:
        self.calls += 1
        if self.calls == 1:
            return _Result(rows=[(i.id, i.payload) for i in self.items])
        return _Result(one=self.items[(self.calls - 2) % len(self.items)])

    async def get(self, _model: Any, _key: Any) -> Any:
        return self.agent

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _session(db: _Db) -> type:
    class _Session:
        async def __aenter__(self) -> _Db:
            return db

        async def __aexit__(self, *exc: object) -> bool:
            return False

    return _Session


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Patch the session, the in-flight read, the publish and the run start; return the recorders."""
    from app.core import database
    from app.services import sub_agent
    from app.services import work_item as work_item_service

    started: list[dict[str, Any]] = []
    published: list[uuid.UUID] = []

    async def _create(_db: object, **kwargs: Any) -> SimpleNamespace:
        started.append(kwargs)
        return SimpleNamespace(id=uuid.uuid4(), metadata_json={})

    async def _publish(wid: uuid.UUID, **_kwargs: Any) -> None:
        published.append(wid)

    monkeypatch.setattr(sub_agent, "create_sub_agent_task", _create)
    monkeypatch.setattr(work_item_service, "publish_transition", _publish)
    monkeypatch.setattr(consumers, "items_with_runs_in_flight", AsyncMock(return_value=set()))
    monkeypatch.setattr(consumers, "has_answer_consumer", AsyncMock(return_value=False))
    monkeypatch.setattr(consumers, "owner_unavailable", AsyncMock(return_value=None))
    monkeypatch.setattr(consumers, "change_recorded", AsyncMock(return_value=False))

    def _use(db: _Db) -> None:
        monkeypatch.setattr(database, "async_session", _session(db))

    return SimpleNamespace(started=started, published=published, use=_use)


def _flagged(**extra: Any) -> dict[str, Any]:
    return {
        "answered_at": NOW.isoformat(),
        "option": "A",
        "label": "Go",
        "answered_by": "Sam",
        "unapplied": True,
        "by_user_id": str(uuid.uuid4()),
        **extra,
    }


# ── acceptance 1: no listener, no inbox: a run of the owner applies it ────


@pytest.mark.asyncio
async def test_an_answer_nothing_takes_starts_one_run_of_the_owner_as_the_person(wired: SimpleNamespace) -> None:
    item = _item(_flagged())
    db = _Db([item], SimpleNamespace(name="Office Assistant", enabled=True))
    wired.use(db)
    out = await consumers.apply_unapplied_answers(item_ids=[item.id])
    assert out["started"] == [item.id] and out["waiting"] == [] and out["replayed"] == []
    [run] = wired.started
    assert run["target_agent_id"] == str(item.owner_agent_id) == run["parent_agent_id"]
    assert run["user_id"] == item.payload["answer"]["by_user_id"]
    assert run["own_run_trigger"] == "run_once" and run["allow_self"] is True
    # The run names the item, so the in-flight read sees it and no second run starts.
    assert run["run_payload"] == {"work_item_id": str(item.id)}
    assert f"claim_work_item(work_item_id='{item.id}')" in run["task_description"]
    assert "payload.answer" in run["task_description"] and "complete the item" in run["task_description"]
    answer = item.payload["answer"]
    assert answer["unapplied"] is False and answer["fallback"]["attempts"] == 1
    assert "ANSWER SENT to Office Assistant" in item.description
    # The ANSWERED note stays the first line (#2891 reads it there); the stamp follows it.
    assert item.description.splitlines()[0] == "ANSWERED by Sam: [A] Go"
    assert db.commits == 1


@pytest.mark.asyncio
async def test_a_retry_stamp_keeps_the_answered_note_first(wired: SimpleNamespace) -> None:
    started_at = (datetime.now(UTC) - consumers.FALLBACK_RETRY_AFTER).isoformat()
    item = _item(_flagged(unapplied=False, fallback={"attempts": 1, "started_at": started_at}))
    item.description = "ANSWERED by Sam: [A] Go\n\nANSWER SENT to A: attempt 1\n\nThe brief."
    wired.use(_Db([item], SimpleNamespace(name="A", enabled=True)))
    out = await consumers.apply_unapplied_answers(item_ids=[item.id])
    assert out["started"] == [item.id]
    lines = item.description.splitlines()
    assert lines[0] == "ANSWERED by Sam: [A] Go"
    assert "attempt 2 of" in lines[2]
    assert item.description.endswith("The brief.")


@pytest.mark.asyncio
async def test_a_run_in_flight_for_the_item_starts_nothing(
    wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _item(_flagged())
    wired.use(_Db([item], SimpleNamespace(name="A", enabled=True)))
    monkeypatch.setattr(consumers, "items_with_runs_in_flight", AsyncMock(return_value={item.id}))
    out = await consumers.apply_unapplied_answers(item_ids=[item.id])
    assert out == {"replayed": [], "started": [], "waiting": [], "failed": []}
    assert wired.started == []


@pytest.mark.asyncio
async def test_a_second_call_inside_the_retry_window_starts_no_second_run(wired: SimpleNamespace) -> None:
    started_at = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    item = _item(_flagged(unapplied=False, fallback={"attempts": 1, "started_at": started_at}))
    wired.use(_Db([item], SimpleNamespace(name="A", enabled=True)))
    out = await consumers.apply_unapplied_answers(item_ids=[item.id])
    assert out["started"] == [] and wired.started == []


def test_the_retry_is_bounded() -> None:
    assert consumers.fallback_due({}, NOW)
    recent = {"fallback": {"attempts": 1, "started_at": (NOW - timedelta(minutes=1)).isoformat()}}
    assert not consumers.fallback_due(recent, NOW)
    old = {"fallback": {"attempts": 1, "started_at": (NOW - consumers.FALLBACK_RETRY_AFTER).isoformat()}}
    assert consumers.fallback_due(old, NOW)
    spent = {"fallback": {"attempts": consumers.FALLBACK_MAX_ATTEMPTS, "started_at": "2020-01-01T00:00:00+00:00"}}
    assert not consumers.fallback_due(spent, NOW)


def test_an_answer_handed_to_a_fallback_run_stays_owed_until_applied() -> None:
    assert consumers.pending_answer({"answer": {"unapplied": True}}) is not None
    assert consumers.pending_answer({"answer": {"unapplied": False, "fallback": {"attempts": 1}}}) is not None
    assert consumers.pending_answer({"answer": {"unapplied": False}}) is None
    assert consumers.pending_answer({"answer": {"unapplied": True, "replayed_at": NOW.isoformat()}}) is None
    assert consumers.pending_answer({}) is None


# ── acceptance 2: a disabled owner: stored, named, replayed on enable ─────


@pytest.mark.asyncio
async def test_a_disabled_owner_starts_nothing_and_its_reason_is_stamped(
    wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _item(_flagged())
    wired.use(_Db([item], SimpleNamespace(name="Desk", enabled=False)))
    monkeypatch.setattr(consumers, "owner_unavailable", AsyncMock(return_value=(consumers.OWNER_DISABLED, "Desk")))
    out = await consumers.apply_unapplied_answers(item_ids=[item.id])
    assert out["waiting"] == [item.id] and wired.started == []
    assert item.payload["answer"]["unapplied"] is True
    assert item.payload["answer"]["unapplied_reason"] == consumers.OWNER_DISABLED


@pytest.mark.asyncio
async def test_owner_unavailable_names_a_disabled_agent_and_a_deactivated_account() -> None:
    item = _item(None)
    disabled = MagicMock()
    disabled.get = AsyncMock(return_value=SimpleNamespace(name="Desk", enabled=False))
    assert await consumers.owner_unavailable(disabled, item) == (consumers.OWNER_DISABLED, "Desk")

    agent = SimpleNamespace(name="Desk", enabled=True, is_company_managed=False, user_id=uuid.uuid4())
    account = SimpleNamespace(is_active=False)
    deactivated = MagicMock()
    deactivated.get = AsyncMock(side_effect=[agent, account])
    assert await consumers.owner_unavailable(deactivated, item) == (consumers.OWNER_DEACTIVATED, "Desk")

    managed = SimpleNamespace(name="Desk", enabled=True, is_company_managed=True, user_id=uuid.uuid4())
    healthy = MagicMock()
    healthy.get = AsyncMock(return_value=managed)
    assert await consumers.owner_unavailable(healthy, item) is None
    item.owner_agent_id = None
    assert await consumers.owner_unavailable(healthy, item) is None


def test_the_reason_reads_by_name_never_automations_off() -> None:
    disabled = consumers.unavailable_owner_text(consumers.OWNER_DISABLED, "Desk")
    deactivated = consumers.unavailable_owner_text(consumers.OWNER_DEACTIVATED, "Desk")
    assert disabled.startswith("Desk is disabled") and "deactivated" in deactivated
    for text in (disabled, deactivated):
        assert "automation" not in text


def test_enabling_an_agent_replays_its_answers() -> None:
    from app.models.agent import Agent

    agent = Agent(name="Desk", enabled=False)
    agent.id = uuid.uuid4()
    agent.enabled = True
    assert consumers.consumer_appeared(agent, inserted=False) == agent.id
    agent.enabled = False
    assert consumers.consumer_appeared(agent, inserted=False) is None


# ── acceptance 3: a consumer created or enabled replays once ──────────────


def test_a_consumer_assignment_created_or_retriggered_replays_its_agent() -> None:
    from app.models.assignment import Assignment

    owner = uuid.uuid4()
    created = Assignment(name="Gate answered", agent_id=owner, trigger_type="platform_event", enabled=True)
    assert consumers.consumer_appeared(created, inserted=True) == owner
    schedule = Assignment(name="Daily", agent_id=owner, trigger_type="schedule", enabled=True)
    assert consumers.consumer_appeared(schedule, inserted=True) is None
    off = Assignment(name="Gate answered", agent_id=owner, trigger_type="platform_event", enabled=False)
    assert consumers.consumer_appeared(off, inserted=True) is None


@pytest.mark.asyncio
async def test_a_consumer_now_there_replays_the_answer_once_and_a_second_call_finds_nothing(
    wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _item(_flagged())
    wired.use(_Db([item], SimpleNamespace(name="A", enabled=True)))
    monkeypatch.setattr(consumers, "has_answer_consumer", AsyncMock(return_value=True))
    first = await consumers.apply_unapplied_answers(agent_id=item.owner_agent_id)
    assert first["replayed"] == [item.id] and wired.published == [item.id] and wired.started == []
    assert item.payload["answer"].get("replayed_at") and "unapplied" not in item.payload["answer"]
    wired.use(_Db([item], SimpleNamespace(name="A", enabled=True)))
    second = await consumers.apply_unapplied_answers(agent_id=item.owner_agent_id)
    assert second["replayed"] == [] and wired.published == [item.id]


def test_the_session_replay_is_scheduled_once_per_agent() -> None:
    session = SimpleNamespace(info={})
    agent = uuid.uuid4()
    consumers._replay_at_commit(session, agent)
    consumers._replay_at_commit(session, agent)
    assert session.info[consumers._SESSION_KEY] == {agent}


def _real_session() -> Any:
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    session = Session(create_engine("sqlite://"))
    session.execute(text("SELECT 1"))
    return session


@pytest.mark.asyncio
async def test_a_real_commit_starts_the_replay_once_and_leaves_the_listeners_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A marked session commits without touching the listener deque it dispatches (merge queue of #5998)."""
    from sqlalchemy import event, text
    from sqlalchemy.orm import Session

    replayed: list[uuid.UUID] = []

    async def _replay(agent_id: uuid.UUID) -> None:
        replayed.append(agent_id)

    monkeypatch.setattr(consumers, "replay_unapplied_answers", _replay)
    monkeypatch.setattr(consumers, "REPLAY_AT_COMMIT_ACTIVE", True)
    seen: list[str] = []

    def _later(_sess: object) -> None:
        seen.append("later")

    event.listen(Session, "after_commit", _later)
    try:
        session = _real_session()
        agent = uuid.uuid4()
        consumers._replay_at_commit(session, agent)
        consumers._replay_at_commit(session, agent)
        session.commit()
        await asyncio.sleep(0)
        assert replayed == [agent] and consumers._SESSION_KEY not in session.info
        assert seen == ["later"]
        session.execute(text("SELECT 1"))
        session.commit()
        await asyncio.sleep(0)
        assert replayed == [agent] and seen == ["later", "later"]
        session.close()
    finally:
        event.remove(Session, "after_commit", _later)
    assert event.contains(Session, "after_commit", consumers._replay_marked_agents)
    assert event.contains(Session, "after_rollback", consumers._forget_marked_agents)


@pytest.mark.asyncio
async def test_a_rolled_back_session_replays_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    replayed: list[uuid.UUID] = []

    async def _replay(agent_id: uuid.UUID) -> None:
        replayed.append(agent_id)

    monkeypatch.setattr(consumers, "replay_unapplied_answers", _replay)
    monkeypatch.setattr(consumers, "REPLAY_AT_COMMIT_ACTIVE", True)
    session = _real_session()
    consumers._replay_at_commit(session, uuid.uuid4())
    session.rollback()
    assert consumers._SESSION_KEY not in session.info
    session.commit()
    await asyncio.sleep(0)
    assert replayed == []
    session.close()


# ── the run payload names the item ────────────────────────────────────────


def test_the_owner_run_names_its_item_on_the_run_payload() -> None:
    import inspect

    from app.services.sub_agent import create_sub_agent_task

    assert "run_payload" in inspect.signature(create_sub_agent_task).parameters


# ── acceptance 5: the finding fires in minutes and its fix applies it ─────


def _rows(rows: list[tuple[uuid.UUID, Any, datetime]]) -> MagicMock:
    db = MagicMock()
    result = MagicMock()
    result.all.return_value = rows
    db.execute = AsyncMock(return_value=result)
    db.get = AsyncMock(return_value=None)
    return db


@pytest.mark.asyncio
async def test_an_answer_nothing_applies_is_a_finding_after_two_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    flagged, ran_out = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(consumers, "items_with_runs_in_flight", AsyncMock(return_value=set()))
    rows = [
        (flagged, {"answer": {"unapplied": True}}, NOW - timedelta(minutes=3)),
        (ran_out, {"answer": {"unapplied": False, "fallback": {"attempts": 1}}}, NOW - timedelta(minutes=3)),
    ]
    unapplied, queued = await signals._answered_unapplied(_rows(rows), True, NOW)
    assert unapplied == [flagged, ran_out] and queued == []


@pytest.mark.asyncio
async def test_the_safe_fix_applies_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    wid = uuid.uuid4()
    apply = AsyncMock(return_value={"replayed": [], "started": [wid], "waiting": [], "failed": []})
    monkeypatch.setattr(consumers, "apply_unapplied_answers", apply)
    finding = signals._finding("answered_decision_unapplied", "1 answered", [wid])
    report = SimpleNamespace(findings=[finding])
    applied = await signals.apply_safe_fixes(report)  # type: ignore[arg-type]
    assert applied == {"answered_decision_unapplied": 1}
    apply.assert_awaited_once_with(item_ids=[wid])
