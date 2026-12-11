"""A Re-check run never writes a stale verdict over an answer, nor re-blocks an answered gate (#4626).

A person pressed Re-check on a decision (no live holder: a run is started on
the item), then answered it seconds later. The run had read the item while it
still waited and never read it again: it wrote "still pending" on the answered
gate and set it ``blocked``. The ask now records the runs it started; the answer
is relayed to them, and until they read the item again their note, park or
close is refused; an ask's run never parks a decision answered after the ask
without a new ask. Redis is a fake; nothing reaches the network or the database.
"""

from __future__ import annotations

import inspect
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item as wi
from app.services import work_item_note_steering as steering

ITEM = str(uuid.uuid4())
TASK = str(uuid.uuid4())
RUN = str(uuid.uuid4())
OTHER_RUN = str(uuid.uuid4())
ASKED_AT = "2026-12-10T10:40:10+00:00"
ANSWERED_AT = "2026-12-10T10:40:20+00:00"


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    async def set(self, key, value, ex=None, nx=False):
        self.values[key] = value
        return True

    async def get(self, key):
        return self.values.get(key)

    async def delete(self, *keys):
        for key in keys:
            for store in (self.values, self.lists, self.hashes):
                store.pop(key, None)
        return len(keys)

    async def expire(self, key, seconds):
        return True

    async def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)
        return len(self.lists[key])

    async def lpop(self, key):
        items = self.lists.get(key) or []
        return items.pop(0) if items else None

    async def lrem(self, key, count, value):
        items = self.lists.get(key) or []
        if value in items:
            items.remove(value)
            return 1
        return 0

    async def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value
        return 1

    async def hdel(self, key, *fields):
        stored = self.hashes.get(key) or {}
        return sum(1 for field in fields if stored.pop(field, None) is not None)

    async def hgetall(self, key):
        return dict(self.hashes.get(key) or {})


@pytest.fixture
def redis(monkeypatch):
    store = _Redis()

    async def _client():
        return store

    monkeypatch.setattr(steering, "redis_client", _client)
    return store


async def _ask_run_live(redis: _Redis) -> None:
    """The ask's run is a background task: a session on its run ids with no item."""
    for run in (TASK, RUN):
        await redis.set(steering.live_key(run), json.dumps({"run": run, "item": ""}))


async def _refuse(*, note: str | None = None, landing: str = "blocked", status: str | None = None) -> None:
    await wi._refuse_write_over_unseen_answer(
        ITEM, [TASK, RUN], note=note, landing=landing, needs_human=None, status=status
    )


def _gate(**kwargs: Any) -> Any:
    fields: dict[str, Any] = {
        "status": "in_progress",
        "needs_human": None,
        "payload": {
            "_ask": {"action": "recheck", "at": ASKED_AT, "via": "run", "run_ids": [TASK, RUN]},
            "answer": {"answered_at": ANSWERED_AT, "option": "approve_once"},
        },
    }
    fields.update(kwargs)
    return SimpleNamespace(**fields)


# The answer lands between the Re-check run's read and its write.


async def test_an_answer_relayed_to_the_live_ask_run_refuses_its_stale_note_and_park(redis):
    await _ask_run_live(redis)
    told = await steering.relay_answer(ITEM, [TASK, RUN], "ANSWERED by Person: [approve_once] Approve once")
    assert told == 2

    with pytest.raises(ValueError) as refused:
        await _refuse(note="Outcome: still pending. Person still needs to decide", landing="in_progress")
    assert str(refused.value) == wi.STALE_ANSWER_REFUSAL
    assert "get_work_item" in str(refused.value)
    with pytest.raises(ValueError):
        await _refuse(landing="blocked", status="blocked")
    with pytest.raises(ValueError):
        await _refuse(landing="done", status="done")


async def test_the_run_reads_the_item_again_then_writes(redis):
    await _ask_run_live(redis)
    await steering.relay_answer(ITEM, [TASK, RUN], "ANSWERED by Person: [approve_once] Approve once")
    # get_work_item marks every relayed entry on the item seen for the reading run.
    await steering.mark_seen([TASK, RUN], item_id=ITEM)
    await _refuse(note="Answered meanwhile: approve once, nothing left to re-check", landing="in_progress")


async def test_the_answer_is_injected_as_a_steer_that_says_it_was_received(redis):
    await _ask_run_live(redis)
    session = steering._Session([TASK, RUN], None)
    await steering.relay_answer(ITEM, [TASK, RUN], "ANSWERED by Person: [approve_once]", title="Gate")
    await session.pump()
    messages = [session.queue.get_nowait() for _ in range(session.queue.qsize())]
    assert len(messages) == 2
    text = messages[0].text
    assert "was answered after you read it" in text
    assert "report this answer as received" in text
    assert "still pending" in text  # what it must not write
    await session.queue.admit(messages)
    await _refuse(note="Answer received", landing="in_progress")


async def test_a_run_whose_session_is_not_open_yet_is_held_too(redis):
    """A queued task has no live session: the answer still waits for it as unseen."""
    assert await steering.relay_answer(ITEM, [TASK, RUN], "ANSWERED by Person: [approve_once]") == 2
    with pytest.raises(ValueError):
        await _refuse(note="still pending", landing="in_progress")


async def test_an_ordinary_relayed_note_does_not_hold_a_note_or_a_park(redis):
    await redis.set(steering.live_key(RUN), json.dumps({"run": RUN, "item": ITEM}))
    await steering.offer(ITEM, RUN, "COLLISION: #12 already open", writer_run_ids=[OTHER_RUN])
    await _refuse(note="noted", landing="blocked", status="blocked")


async def test_another_run_and_a_person_are_not_held(redis):
    await _ask_run_live(redis)
    await steering.relay_answer(ITEM, [TASK, RUN], "ANSWERED by Person")
    await wi._refuse_write_over_unseen_answer(
        ITEM, [OTHER_RUN], note="x", landing="blocked", needs_human=None, status="blocked"
    )
    await wi._refuse_write_over_unseen_answer(ITEM, None, note="x", landing="blocked", needs_human=None, status=None)


# An unanswered gate: Re-check behaves as before.


async def test_an_unanswered_gate_keeps_the_recheck_behaviour(redis):
    await _ask_run_live(redis)
    await _refuse(note="Outcome: still pending", landing="blocked", status="blocked")
    unanswered = _gate(status="blocked", needs_human=True, payload={"_ask": {"at": ASKED_AT, "run_ids": [TASK, RUN]}})
    wi._refuse_ask_run_reblocking_answer(unanswered, [RUN], landing="blocked", needs_human=None, new_ask=None)


async def test_the_store_down_never_holds_a_write(monkeypatch):
    async def _down():
        raise ConnectionError("redis down")

    monkeypatch.setattr(steering, "redis_client", _down)
    assert await steering.relay_answer(ITEM, [TASK, RUN], "ANSWERED") == 0
    await _refuse(note="x", landing="blocked", status="blocked")


# Never re-block an answered decision, whether its answering run still runs or already finished.


@pytest.mark.parametrize("status", ["open", "claimed", "in_progress", "done"])
def test_the_ask_run_never_parks_a_decision_answered_after_the_ask(status: str) -> None:
    gate = _gate(status=status)
    with pytest.raises(ValueError) as refused:
        wi._refuse_ask_run_reblocking_answer(gate, [RUN], landing="blocked", needs_human=None, new_ask=None)
    assert str(refused.value) == wi.ANSWERED_REBLOCK_REFUSAL
    with pytest.raises(ValueError):
        wi._refuse_ask_run_reblocking_answer(gate, [TASK], landing="in_progress", needs_human=True, new_ask=None)


def test_a_done_gate_stays_done_for_the_ask_run() -> None:
    """The finished-item guard refuses it as well: an answered, completed gate never goes back to blocked."""
    gate = _gate(status="done")
    with pytest.raises(ValueError):
        wi._refuse_work_on_finished_item(gate, "blocked")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        wi._refuse_ask_run_reblocking_answer(gate, [RUN], landing="blocked", needs_human=None, new_ask=None)


def test_a_new_ask_another_run_or_an_older_answer_goes_through() -> None:
    gate = _gate()
    wi._refuse_ask_run_reblocking_answer(
        gate, [RUN], landing="blocked", needs_human=True, new_ask={"question": "Again?", "options": []}
    )
    wi._refuse_ask_run_reblocking_answer(gate, [OTHER_RUN], landing="blocked", needs_human=None, new_ask=None)
    wi._refuse_ask_run_reblocking_answer(gate, [RUN], landing="in_progress", needs_human=None, new_ask=None)
    older = _gate(payload={**_gate().payload, "answer": {"answered_at": "2026-12-10T10:00:00+00:00", "option": "A"}})
    wi._refuse_ask_run_reblocking_answer(older, [RUN], landing="blocked", needs_human=None, new_ask=None)
    no_runs = _gate(payload={"_ask": {"at": ASKED_AT}, "answer": {"answered_at": ANSWERED_AT}})
    wi._refuse_ask_run_reblocking_answer(no_runs, [RUN], landing="blocked", needs_human=None, new_ask=None)


# The ask records its run; the answer reaches it; the prompt says to read again.


def test_the_ask_records_the_task_and_its_run() -> None:
    task = SimpleNamespace(id=TASK, metadata_json={"assignment_run_id": RUN})
    assert wi.ask_task_run_ids(task) == [TASK, RUN]
    assert wi.ask_task_run_ids(SimpleNamespace(id=TASK, metadata_json={})) == [TASK]
    assert wi.ask_task_run_ids(None) == []
    assert wi.ask_run_ids({"_ask": {"run_ids": [TASK, RUN]}}) == [TASK, RUN]
    assert wi.ask_run_ids({"_ask": {"at": ASKED_AT}}) == []
    assert wi.ask_run_ids(None) == []


def test_the_recheck_prompt_says_to_read_again_before_the_verdict() -> None:
    prompt = wi.ask_run_prompt("recheck", ITEM, "Person", None)
    assert "Read it again right before you write your verdict" in prompt
    assert "report the answer as received" in prompt


def test_the_guards_and_the_relay_are_wired() -> None:
    update = inspect.getsource(wi.update_work_item)
    agent_block = update.index("if writer_run_ids is not None:\n            _refuse_work_on_finished_item")
    assert agent_block < update.index("await _refuse_write_over_unseen_answer(") < update.index("item.status = status")
    assert agent_block < update.index("_refuse_ask_run_reblocking_answer(") < update.index("item.status = status")
    answer = inspect.getsource(wi.answer_work_item)
    assert answer.count("await _relay_answer_to_ask_runs(") == 3
    ask = inspect.getsource(wi.ask_work_item)
    assert "await _record_ask_runs(wid, ask_task_run_ids(task))" in ask
