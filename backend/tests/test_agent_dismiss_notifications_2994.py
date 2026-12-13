"""An agent marks read entries of the bell of the person it acts for (#2994).

``dismiss_my_notifications`` writes the read state the bell's own dismiss route
writes, for the acting person only; a decision entry is refused, an id that is
not on the bell is reported and never written, and each write is audit-logged.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.services import notification_feed_tool as bell

_REMINDER = {"id": str(uuid.uuid4()), "kind": "reminder", "title": "Scheduled work item done", "unread": True}
_DECISION = {"id": str(uuid.uuid4()), "kind": "decision", "source": "run", "awaiting_answer": True, "unread": True}
_WAITING = {"id": f"work_item:{uuid.uuid4()}", "kind": "decision", "source": "work_item", "unread": True}


class _Db:
    def __init__(self, users):
        self.users = users
        self.commits = 0

    async def get(self, _model, key):
        return self.users.get(key)

    async def commit(self):
        self.commits += 1


def _session(db):
    @asynccontextmanager
    async def _open():
        yield db

    return _open


@pytest.fixture
def world(monkeypatch):
    me = SimpleNamespace(id=uuid.uuid4(), is_active=True, email="me@example.com")
    db = _Db({me.id: me})
    state = {"read_at": None, "dismissed": [], "audits": [], "feeds": []}

    async def _feed(_db, user, *, limit, offset=0, decisions_only=False):
        state["feeds"].append(user.id)
        return {"items": [_REMINDER, _DECISION, _WAITING]}

    async def _load(_db, user_id):
        assert user_id == me.id
        return state["read_at"], list(state["dismissed"])

    async def _save(_db, user_id, *, read_at, dismissed):
        assert user_id == me.id
        state["dismissed"] = list(dismissed)

    async def _audit(_db, **kwargs):
        state["audits"].append(kwargs)

    import app.core.database as database
    import app.services.audit as audit
    import app.services.notification_feed as feed

    monkeypatch.setattr(database, "async_session", _session(db))
    monkeypatch.setattr(feed, "build_feed", _feed)
    monkeypatch.setattr(feed, "load_read_state", _load)
    monkeypatch.setattr(feed, "save_read_state", _save)
    monkeypatch.setattr(audit, "log_audit", _audit)
    return SimpleNamespace(me=me, db=db, state=state)


def test_the_dismissal_is_a_coordination_function():
    from app.services.builtin_tools.work_items import build_work_item_tools

    definitions, executor = build_work_item_tools(None, str(uuid.uuid4()), str(uuid.uuid4()))
    assert bell.DISMISS_TOOL_NAME in {d.name for d in definitions}
    assert bell.DISMISS_TOOL_NAME in executor.tool_names


@pytest.mark.asyncio
async def test_a_reminder_is_marked_read_and_audited(world):
    agent = str(uuid.uuid4())
    answer = await bell.build_dismiss_my_notifications(str(world.me.id), agent)(ids=[_REMINDER["id"]])
    assert world.state["dismissed"] == [_REMINDER["id"]]
    assert "1 entry(ies) marked read (1 newly)" in answer
    assert world.state["feeds"] == [world.me.id]
    assert world.db.commits == 1
    (entry,) = world.state["audits"]
    assert entry["user"] is world.me and entry["entity_type"] == "notification"
    assert entry["details"] == {"agent_id": agent, "ids": [_REMINDER["id"]], "via_agent": True}


@pytest.mark.asyncio
async def test_a_second_dismissal_writes_nothing(world):
    world.state["dismissed"] = [_REMINDER["id"]]
    answer = await bell.build_dismiss_my_notifications(str(world.me.id))(ids=_REMINDER["id"])
    assert "(0 newly)" in answer
    assert world.state["audits"] == [] and world.db.commits == 0


@pytest.mark.asyncio
async def test_decisions_are_refused(world):
    ids = [_DECISION["id"], _WAITING["id"]]
    answer = await bell.build_dismiss_my_notifications(str(world.me.id))(ids=ids)
    assert world.state["dismissed"] == [] and world.state["audits"] == []
    assert "Refused, decisions" in answer
    assert all(i in answer for i in ids)


@pytest.mark.asyncio
async def test_an_id_off_the_bell_is_reported_and_not_written(world):
    stranger = str(uuid.uuid4())
    answer = await bell.build_dismiss_my_notifications(str(world.me.id))(ids=[stranger, _REMINDER["id"]])
    assert world.state["dismissed"] == [_REMINDER["id"]]
    assert f"Not on the bell, nothing written: {stranger}" in answer


@pytest.mark.asyncio
async def test_no_ids_and_too_many_ids_are_refused(world):
    dismiss = bell.build_dismiss_my_notifications(str(world.me.id))
    assert "ids is required" in await dismiss(ids=[])
    too_many = [str(uuid.uuid4()) for _ in range(bell.MAX_DISMISS_IDS + 1)]
    assert "at most" in await dismiss(ids=too_many)
    assert world.state["feeds"] == []


@pytest.mark.asyncio
async def test_the_bell_of_nobody_is_not_written(world):
    assert "acts for nobody" in await bell.build_dismiss_my_notifications(None)(ids=[_REMINDER["id"]])
    assert world.state["feeds"] == [] and world.state["dismissed"] == []


def test_decision_entries_are_named():
    assert bell.is_decision_entry(_DECISION) and bell.is_decision_entry(_WAITING)
    assert not bell.is_decision_entry(_REMINDER)
    # #5257: a former decision kind is no decision any more.
    assert not bell.is_decision_entry({"id": str(uuid.uuid4()), "kind": "hitl", "unread": True})
