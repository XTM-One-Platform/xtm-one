# SPDX-License-Identifier: Apache-2.0

"""A task whose parent armed a timer naming it survives worker loss, and a park promises no pick-up nothing does (#4785)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest


def _task(**extra) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        status="pending",
        started_at=extra.pop("started_at", None),
        conversation_id=extra.pop("conversation_id", None),
        parent_agent_id=extra.pop("parent_agent_id", uuid.uuid4()),
        metadata_json={"parent_run_id": str(uuid.uuid4()), **extra},
    )


class _Db:
    """Answers each read with the next list of ids; records each statement."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.statements: list = []

    async def execute(self, statement):
        self.statements.append(statement)
        ids = self.answers.pop(0) if self.answers else []

        class _R:
            def all(self):
                return [(i,) for i in ids]

        return _R()


@pytest.mark.asyncio
async def test_the_timer_read_names_the_owner_the_armed_state_and_the_task_id():
    from app.services import sub_agent

    task = _task()
    timer = uuid.uuid4()
    db = _Db([timer])
    assert await sub_agent.adopting_timer_ids(db, task) == [str(timer)]
    sql = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "platform_timers" in sql
    assert str(task.parent_agent_id).replace("-", "") in sql.replace("-", "")
    assert str(task.id) in sql
    assert "'armed'" in sql


@pytest.mark.asyncio
async def test_a_failed_timer_read_adopts_nothing():
    from app.services import sub_agent

    class _Broken:
        async def execute(self, _statement):
            raise RuntimeError("down")

    assert await sub_agent.adopting_timer_ids(_Broken(), _task()) == []
    assert await sub_agent.adopting_timer_ids(_Db([uuid.uuid4()]), _task(parent_agent_id=None)) == []


@pytest.mark.asyncio
async def test_a_completed_parent_with_an_armed_timer_keeps_its_started_task():
    from app.services import sub_agent

    started = _task(started_at=object())
    # No adopting work item, one armed timer naming the task.
    db = _Db([], [uuid.uuid4()])
    assert await sub_agent.task_collected_after_parent(db, started, "completed") is True
    assert len(db.statements) == 2


@pytest.mark.asyncio
async def test_without_item_or_timer_the_task_is_gone_as_before():
    from app.services import sub_agent

    assert await sub_agent.task_collected_after_parent(_Db([], []), _task(), "completed") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "cancelled", "skipped"])
async def test_a_failed_parent_is_gone_whatever_timer_waits(status):
    from app.services import sub_agent

    db = _Db([uuid.uuid4()], [uuid.uuid4()])
    assert await sub_agent.task_collected_after_parent(db, _task(), status) is False
    assert db.statements == []


@pytest.mark.asyncio
async def test_the_assignment_sweep_spares_a_timer_adopted_task(monkeypatch):
    from app.services import orchestration_engine, sub_agent

    orphan, timed = _task(), _task()

    async def _none(*_a, **_k):
        return None

    async def _no_items(_db, _task):
        return []

    async def _timers(_db, task):
        return ["timer"] if task is timed else []

    class _SweepDb:
        async def execute(self, _statement):
            class _R:
                def scalars(self):
                    return self

                def all(self):
                    return [orphan, timed]

            return _R()

        async def commit(self):
            return None

    monkeypatch.setattr(orchestration_engine, "get_execution_by_dedup_key", _none)
    monkeypatch.setattr(sub_agent, "_update_task_delegation", _none)
    monkeypatch.setattr(sub_agent, "_cancel_child_run", _none)
    monkeypatch.setattr(sub_agent, "_record_no_turn_ledger", lambda task: None)
    monkeypatch.setattr(sub_agent, "adopting_work_item_ids", _no_items)
    monkeypatch.setattr(sub_agent, "adopting_timer_ids", _timers)
    ids = await sub_agent.cancel_unstarted_tasks_of_ended_run(_SweepDb(), "r1", spare_adopted=True)
    assert ids == [str(orphan.id)]
    assert timed.status == "pending"


def test_an_uncollected_task_gets_no_pick_up_promise():
    from app.tools.agent_loop import waiting_on_tasks_message

    tid = str(uuid.uuid4())
    text = waiting_on_tasks_message([tid], {}, [tid])
    assert "pick this up automatically" not in text
    assert "Nothing will collect its result after this run ends" in text
    assert "arm a timer naming the task" in text
    two = [str(uuid.uuid4()), str(uuid.uuid4())]
    plural = waiting_on_tasks_message(two, {}, two)
    assert "Nothing will collect their results" in plural and "pick this up" not in plural


def test_a_collected_task_keeps_the_current_message():
    from app.tools.agent_loop import waiting_on_tasks_message

    tid = str(uuid.uuid4())
    assert waiting_on_tasks_message([tid], {}, []) == waiting_on_tasks_message([tid], {})
    assert "pick this up automatically" in waiting_on_tasks_message([tid], {})


@pytest.mark.asyncio
async def test_the_park_reads_collectors_only_when_the_condition_offers_them():
    from app.tools.agent_loop import build_waiting_on_tasks_message

    tid = str(uuid.uuid4())
    seen: list = []

    async def _condition(_ids):
        return False, {}

    async def _uncollected(ids):
        seen.append(list(ids))
        return list(ids)

    # A chat turn's condition carries no ``uncollected``: the promise stays.
    chat = await build_waiting_on_tasks_message([], [tid], _condition)
    assert "pick this up automatically" in chat and seen == []

    async def _assignment(_ids):
        return False, {}

    _assignment.uncollected = _uncollected  # type: ignore[attr-defined]
    text = await build_waiting_on_tasks_message([], [tid], _assignment)
    assert seen == [[tid]]
    assert "pick this up automatically" not in text

    async def _broken(_ids):
        raise RuntimeError("down")

    _assignment.uncollected = _broken  # type: ignore[attr-defined]
    assert "pick this up automatically" in await build_waiting_on_tasks_message([], [tid], _assignment)


def test_only_a_run_without_conversation_gets_the_collector_read():
    from app.services.builtin_tools.wait import make_task_condition

    user = str(uuid.uuid4())
    assert getattr(make_task_condition(user), "uncollected", None) is not None
    assert getattr(make_task_condition(user, conversation_id=str(uuid.uuid4())), "uncollected", None) is None


@pytest.mark.asyncio
async def test_uncollected_ids_skip_conversation_item_and_timer_collected_tasks(monkeypatch):
    from app.core import database
    from app.services import sub_agent

    user = uuid.uuid4()
    orphan, chatted, timed = _task(), _task(conversation_id=uuid.uuid4()), _task()

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def execute(self, _statement):
            class _R:
                def scalars(self):
                    return self

                def all(self):
                    return [orphan, chatted, timed]

            return _R()

    async def _adopted(_db, task):
        return task is timed

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(sub_agent, "task_adopted", _adopted)
    ids = [str(orphan.id), str(chatted.id), str(timed.id), "not-a-uuid"]
    assert await sub_agent.uncollected_task_ids(ids, str(user)) == [str(orphan.id)]
    assert await sub_agent.uncollected_task_ids(ids, None) == []
