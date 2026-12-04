"""An administrator's hand on the render lane (#3858): move a queued render to a place, preempt the render being
made with its segments kept, cancel another user's job audited, and each owner told in ``get_video_jobs``."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models.video_studio import JOB_RUNNING
from app.services import orchestration_reconciler as reconciler
from app.services.video_studio import jobs, render_priority
from app.tools.base import ToolCall

ADMIN = SimpleNamespace(id=uuid.uuid4(), role="admin", email="admin@example.com")
MEMBER = SimpleNamespace(id=uuid.uuid4(), role="user", email="member@example.com")
T0 = datetime(2026, 12, 4, 20, 0, tzinfo=UTC)


def _execution(render_id: str, state: str, minutes: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        state=state,
        run_at=T0 + timedelta(minutes=minutes),
        created_at=T0 + timedelta(minutes=minutes),
        payload={"render_id": render_id},
    )


def _entry(place: int, execution: SimpleNamespace, progress: int = 0) -> render_priority.LaneEntry:
    return render_priority.LaneEntry(
        place=place,
        render_id=execution.payload["render_id"],
        execution_id=execution.id,
        video_id=None,
        video="Film",
        owner="owner@example.com",
        progress=progress,
        running=execution.state == "running",
    )


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return iter(self._rows)


class _Db:
    """A session that answers the lane's executions."""

    def __init__(self, executions):
        self.rows = list(executions)
        self.flushed = 0

    async def execute(self, _statement):
        return _Rows(self.rows)

    async def flush(self):
        self.flushed += 1


def _lane(monkeypatch, running_progress: int = 40):
    running = _execution(str(uuid.uuid4()), "running", 0)
    queued = [_execution(str(uuid.uuid4()), "pending", minute) for minute in (1, 2, 3)]
    entries = [_entry(0, running, running_progress)] + [_entry(place, row) for place, row in enumerate(queued, start=1)]

    async def lane(_db):
        return entries

    async def head(_db, _adapter, *, now=None, excluding=None):
        return T0 - timedelta(seconds=1)

    monkeypatch.setattr(render_priority, "lane", lane)
    from app.services import orchestration_engine

    monkeypatch.setattr(orchestration_engine, "head_of_queue", head)
    return running, queued, _Db([running, *queued])


def test_a_member_is_refused(monkeypatch):
    _running, queued, db = _lane(monkeypatch)
    with pytest.raises(render_priority.NotAllowedError):
        asyncio.run(render_priority.move(db, user=MEMBER, render_id=queued[2].payload["render_id"]))
    assert all(render_priority.NOTICE_PAYLOAD_KEY not in row.payload for row in queued)


def test_an_administrator_moves_a_render_first_and_each_owner_passed_is_told(monkeypatch):
    running, queued, db = _lane(monkeypatch)
    last = queued[2]
    moved = asyncio.run(render_priority.move(db, user=ADMIN, render_id=last.payload["render_id"], place=1))
    assert moved.place == 1 and moved.preempted is None
    assert moved.passed == (queued[0].payload["render_id"], queued[1].payload["render_id"])
    assert last.run_at < queued[0].run_at
    assert "from place 3 to place 1" in render_priority.notice_of(last)
    assert all("moved ahead of it" in render_priority.notice_of(row) for row in queued[:2])
    assert render_priority.PREEMPT_PAYLOAD_KEY not in running.payload


def test_a_move_to_a_middle_place_lands_between_its_neighbours(monkeypatch):
    _running, queued, db = _lane(monkeypatch)
    last = queued[2]
    moved = asyncio.run(render_priority.move(db, user=ADMIN, render_id=last.payload["render_id"], place=2))
    assert moved.place == 2 and moved.passed == (queued[1].payload["render_id"],)
    assert queued[0].run_at < last.run_at < queued[1].run_at


def test_a_preempt_asks_the_running_render_back_and_puts_the_moved_one_before_it(monkeypatch):
    running, queued, db = _lane(monkeypatch, running_progress=40)
    last = queued[2]
    moved = asyncio.run(render_priority.move(db, user=ADMIN, render_id=last.payload["render_id"], preempt=True))
    assert moved.preempted == running.payload["render_id"]
    assert running.payload[render_priority.PREEMPT_PAYLOAD_KEY]["for"] == last.payload["render_id"]
    assert "segments kept" in render_priority.notice_of(running)
    # It goes back to the queue with its own run_at, second behind the render moved before it.
    assert last.run_at < running.run_at < queued[0].run_at


def test_a_render_past_its_frames_is_never_preempted(monkeypatch):
    running, queued, db = _lane(monkeypatch, running_progress=render_priority.FRAMES_END_PROGRESS)
    moved = asyncio.run(render_priority.move(db, user=ADMIN, render_id=queued[2].payload["render_id"], preempt=True))
    assert moved.preempted is None and "past its frames" in moved.not_preempted
    assert render_priority.PREEMPT_PAYLOAD_KEY not in running.payload
    assert "goes next after it" in moved.words()


def test_a_running_render_is_not_moved(monkeypatch):
    running, _queued, db = _lane(monkeypatch)
    with pytest.raises(ValueError, match="being made already"):
        asyncio.run(render_priority.move(db, user=ADMIN, render_id=running.payload["render_id"]))


def test_a_preempt_sets_the_slot_give_back_of_its_holder_once(monkeypatch):
    execution_id = uuid.uuid4()
    holder = reconciler._SlotHolder(adapter=jobs.RENDER_ADAPTER, since=T0)
    monkeypatch.setitem(reconciler._slot_holders, execution_id, holder)
    assert reconciler.give_back_now(execution_id) is True and holder.give_back.is_set()
    assert reconciler.give_back_now(execution_id) is False
    assert reconciler.give_back_now(uuid.uuid4()) is False


def test_honour_preempts_gives_back_and_clears_the_request(monkeypatch):
    from app.services.video_studio import render_priority as module

    row = SimpleNamespace(id=uuid.uuid4(), payload={"render_id": "r", module.PREEMPT_PAYLOAD_KEY: {"by": "a"}})
    given: list = []

    class _Session:
        async def execute(self, _statement):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row]))

        async def commit(self):
            return None

    @asynccontextmanager
    async def session():
        yield _Session()

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", session)
    monkeypatch.setattr(reconciler, "give_back_now", lambda execution_id: given.append(execution_id) or True)
    assert asyncio.run(module.honour_preempts("worker-1")) == [row.id]
    assert given == [row.id] and module.PREEMPT_PAYLOAD_KEY not in row.payload


def test_an_administrator_cancels_anyones_job_and_a_member_only_their_own():
    theirs = SimpleNamespace(user_id=uuid.uuid4(), status=JOB_RUNNING)
    assert jobs.may_cancel(theirs, ADMIN) is True
    assert jobs.may_cancel(theirs, MEMBER) is False
    assert jobs.may_cancel(SimpleNamespace(user_id=MEMBER.id), MEMBER) is True


def test_the_queue_answer_names_the_move_to_its_owner():
    place = jobs.QueuePlace(running=1, ahead=0, per_worker=1, lane="render", notice="moved by an administrator")
    assert place.as_dict()["moved_by_administrator"] == "moved by an administrator"
    state = SimpleNamespace(status=jobs.STATE_QUEUED, held=None, queue=place, kind="render")
    assert "moved by an administrator" in jobs.describe(state)


def test_the_tool_refuses_a_member_and_lists_the_lane_for_an_administrator(monkeypatch):
    from app.services.builtin_tools import video_studio as tool

    who = {"user": MEMBER}

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(commit=lambda: asyncio.sleep(0))

    async def find_user(_db, _user_id):
        return who["user"]

    running, queued, _db = _lane(monkeypatch)
    monkeypatch.setattr(tool, "async_session", session)
    monkeypatch.setattr(tool, "_user", find_user)
    _definitions, executor = tool.build_video_studio_tools(None, str(MEMBER.id), None)
    refused = asyncio.run(executor.execute_tool(ToolCall(id="p1", name="prioritize_video_render", arguments={})))
    assert refused.is_error and "Only an administrator" in refused.content
    who["user"] = ADMIN
    listed = asyncio.run(executor.execute_tool(ToolCall(id="p2", name="prioritize_video_render", arguments={})))
    assert not listed.is_error
    assert running.payload["render_id"] in listed.content and queued[2].payload["render_id"] in listed.content
    assert "place 3" in listed.content
