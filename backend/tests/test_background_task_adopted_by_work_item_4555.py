# SPDX-License-Identifier: Apache-2.0

"""A background task whose parent completed is kept while an open work item collects it (#4555)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest


def _task(**extra) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        status="pending",
        error=None,
        completed_at=None,
        started_at=extra.pop("started_at", None),
        conversation_id=extra.pop("conversation_id", None),
        parent_agent_id=extra.pop("parent_agent_id", uuid.uuid4()),
        metadata_json={"parent_run_id": str(uuid.uuid4()), **extra},
    )


class _ItemsDb:
    """Answers the adopting-items read with *ids*; records each statement."""

    def __init__(self, ids):
        self.ids = ids
        self.statements: list = []

    async def execute(self, statement):
        self.statements.append(statement)
        ids = self.ids

        class _R:
            def all(self):
                return [(i,) for i in ids]

        return _R()


@pytest.mark.asyncio
async def test_the_read_names_the_owner_the_open_statuses_and_the_task_id():
    from app.services import sub_agent

    task = _task()
    item = uuid.uuid4()
    db = _ItemsDb([item])
    assert await sub_agent.adopting_work_item_ids(db, task) == [str(item)]
    sql = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "owner_agent_id" in sql
    assert str(task.parent_agent_id).replace("-", "") in sql.replace("-", "")
    assert str(task.id) in sql
    assert "'done'" in sql and "'cancelled'" in sql and "NOT IN" in sql.upper()


@pytest.mark.asyncio
async def test_a_failed_read_adopts_nothing():
    from app.services import sub_agent

    class _Broken:
        async def execute(self, _statement):
            raise RuntimeError("down")

    assert await sub_agent.adopting_work_item_ids(_Broken(), _task()) == []
    assert await sub_agent.adopting_work_item_ids(_ItemsDb([uuid.uuid4()]), _task(parent_agent_id=None)) == []


@pytest.mark.asyncio
async def test_a_completed_parent_with_an_open_adopting_item_keeps_its_task():
    from app.services import sub_agent

    started = _task(started_at=object())
    assert await sub_agent.task_collected_after_parent(_ItemsDb([uuid.uuid4()]), started, "completed") is True


@pytest.mark.asyncio
async def test_without_an_open_adopting_item_the_task_is_gone_as_before():
    from app.services import sub_agent

    # A done or cancelled item is filtered out by the read: nothing comes back.
    assert await sub_agent.task_collected_after_parent(_ItemsDb([]), _task(), "completed") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "cancelled", "skipped"])
async def test_a_failed_or_cancelled_parent_is_gone_whatever_item_waits(status):
    from app.services import sub_agent

    db = _ItemsDb([uuid.uuid4()])
    assert await sub_agent.task_collected_after_parent(db, _task(), status) is False
    assert db.statements == []


@pytest.mark.asyncio
async def test_a_live_parent_or_a_conversation_collects_without_reading_items():
    from app.services import sub_agent

    db = _ItemsDb([])
    assert await sub_agent.task_collected_after_parent(db, _task(), "running") is True
    assert await sub_agent.task_collected_after_parent(db, _task(conversation_id=uuid.uuid4()), "completed") is True
    assert db.statements == []


class _SweepDb:
    def __init__(self, rows):
        self.rows = rows

    async def execute(self, _statement):
        rows = self.rows

        class _R:
            def scalars(self):
                return self

            def all(self):
                return list(rows)

        return _R()

    async def commit(self):
        return None


def _quiet_sweep(monkeypatch, adopted):
    from app.services import orchestration_engine, sub_agent

    async def _none(*_a, **_k):
        return None

    async def _adopters(_db, task):
        return ["item"] if task in adopted else []

    monkeypatch.setattr(orchestration_engine, "get_execution_by_dedup_key", _none)
    monkeypatch.setattr(sub_agent, "_update_task_delegation", _none)
    monkeypatch.setattr(sub_agent, "_cancel_child_run", _none)
    monkeypatch.setattr(sub_agent, "_record_no_turn_ledger", lambda task: None)
    monkeypatch.setattr(sub_agent, "adopting_work_item_ids", _adopters)


@pytest.mark.asyncio
async def test_the_assignment_sweep_spares_an_adopted_task_only(monkeypatch):
    from app.services import sub_agent

    orphan, adopted = _task(), _task()
    _quiet_sweep(monkeypatch, [adopted])
    ids = await sub_agent.cancel_unstarted_tasks_of_ended_run(_SweepDb([orphan, adopted]), "r1", spare_adopted=True)
    assert ids == [str(orphan.id)]
    assert adopted.status == "pending" and orphan.status == "cancelled"


@pytest.mark.asyncio
async def test_the_sweep_of_a_failed_run_spares_nothing(monkeypatch):
    from app.services import sub_agent

    adopted = _task()
    _quiet_sweep(monkeypatch, [adopted])
    ids = await sub_agent.cancel_unstarted_tasks_of_ended_run(_SweepDb([adopted]), "r1")
    assert ids == [str(adopted.id)]


@pytest.mark.asyncio
async def test_the_delegated_sweep_spares_conversation_and_adopted_tasks(monkeypatch):
    from app.services import sub_agent

    orphan, adopted, chatted = _task(), _task(), _task(conversation_id=uuid.uuid4())
    _quiet_sweep(monkeypatch, [adopted])
    ids = await sub_agent.cancel_unstarted_tasks_of_ended_run(
        _SweepDb([orphan, adopted, chatted]), "r1", spare_collected=True
    )
    assert ids == [str(orphan.id)]


@pytest.mark.asyncio
async def test_the_end_of_an_adopted_task_wakes_its_item(monkeypatch):
    from app.core import database
    from app.services import platform_events, sub_agent, work_item

    task = _task()
    task.target_agent_id = uuid.uuid4()
    task.result = "done"

    class _Session:
        async def __aenter__(self):
            return SimpleNamespace(get=_get)

        async def __aexit__(self, *_exc):
            return False

    async def _get(_model, _id):
        return task

    async def _publish(*_a, **_k):
        return None

    async def _spawning(_run):
        return "spawning"

    async def _adopters(_task):
        return ["spawning", "follow-up"]

    woken: list = []

    async def _wake(item_id, *, task_id, outcome):
        woken.append((item_id, outcome))
        return "reopened"

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(platform_events, "publish", _publish)
    monkeypatch.setattr(sub_agent, "_spawning_work_item", _spawning)
    monkeypatch.setattr(sub_agent, "_adopters_of", _adopters)
    monkeypatch.setattr(work_item, "wake_on_background_task", _wake)
    await sub_agent._publish_platform_task_event(str(task.id), "completed")
    assert woken == [("spawning", "completed"), ("follow-up", "completed")]
