"""A delegated background task resumed after a cut names read_file_content only to a target that can call it (#4858)."""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.services import background_checkpoint, sub_agent
from app.services.background_checkpoint import TaskReplay
from app.services.turn_checkpoint import ResumedWork


class _Result:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _Session:
    def __init__(self, row):
        self._row = row

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, *_a, **_k):
        return _Result(self._row)


def _patch_session(monkeypatch, row):
    monkeypatch.setattr("app.core.database.async_session", lambda: _Session(row))


async def test_a_target_with_the_files_suite_is_offered_the_reader(monkeypatch):
    _patch_session(monkeypatch, (["files"], [], None))
    assert await sub_agent._target_offers_file_reader(str(uuid.uuid4())) is True


async def test_a_target_without_the_files_suite_is_not_offered_the_reader(monkeypatch):
    _patch_session(monkeypatch, (["web"], [], None))
    assert await sub_agent._target_offers_file_reader(str(uuid.uuid4())) is False


async def test_a_denied_reader_is_not_offered(monkeypatch):
    _patch_session(monkeypatch, (["files"], ["read_file_content"], None))
    assert await sub_agent._target_offers_file_reader(str(uuid.uuid4())) is False


@pytest.mark.parametrize("row", [None, SimpleNamespace(id=1)])
async def test_an_unreadable_target_keeps_the_reader_on_doubt(monkeypatch, row):
    _patch_session(monkeypatch, row)
    assert await sub_agent._target_offers_file_reader(str(uuid.uuid4())) is True


async def test_no_target_id_keeps_the_reader_on_doubt():
    assert await sub_agent._target_offers_file_reader("not-a-uuid") is True


def test_the_task_resume_passes_the_target_decision_to_the_replay():
    source = inspect.getsource(sub_agent._execute_sub_agent_task)
    start = source.index("_task_replay = await background_checkpoint.load_task_replay(")
    call = source[start : source.index("refused_resume", start)]
    assert "file_reader=await _target_offers_file_reader(target_agent_id)" in call


async def test_a_reclaimed_task_of_a_target_without_files_loads_its_replay_without_the_reader(monkeypatch):
    from tests.test_background_edition_gate import (ENTERPRISE,
                                                    _patch_task_collaborators,
                                                    _pin, _task_row,
                                                    _TaskSession)

    _pin(monkeypatch, **ENTERPRISE)
    monkeypatch.setattr("app.services.quota.quota_store_out", AsyncMock(return_value=False))
    monkeypatch.setattr(sub_agent, "credit_lost_attempts", AsyncMock())
    monkeypatch.setattr(sub_agent, "_target_offers_file_reader", AsyncMock(return_value=False))
    task = _task_row()
    target = SimpleNamespace(id=uuid.uuid4(), name="Exposure analyst", handover_agent_ids=[])
    monkeypatch.setattr("app.core.database.async_session", lambda: _TaskSession([task, target, task]))
    monkeypatch.setattr("app.api.v1.helpers.get_user_group_ids", AsyncMock(return_value=[]))
    _patch_task_collaborators(monkeypatch)
    replay = TaskReplay(resumed=ResumedWork(found=True), history=[], turn_id="attempt-2")
    load = AsyncMock(return_value=replay)
    monkeypatch.setattr(background_checkpoint, "load_task_replay", load)
    monkeypatch.setattr(background_checkpoint, "discard_task_checkpoint", AsyncMock())

    await sub_agent._execute_sub_agent_task(
        task_id=str(task.id),
        user_id=str(task.user_id),
        target_agent_id=str(target.id),
        task_description="Summarise the new exposures",
        timeout_seconds=600,
        attempt=3,
    )

    load.assert_awaited_once()
    assert load.await_args.kwargs["file_reader"] is False
