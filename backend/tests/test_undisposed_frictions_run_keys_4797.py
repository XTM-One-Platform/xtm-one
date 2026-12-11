"""``run.completed_with_undisposed_frictions`` carries the run's real counters (#4797).

Its run keys (actions, acted, completed_calls, resumes, resumed, partial, stop_reason,
lost_to_restarts and the scope) come from the same builder as the run's own
``run.completed`` payload, never the defaults of a run it did not read.
"""

from __future__ import annotations

import asyncio
import uuid

from app.services import assignment_engine, frictions, platform_events

AGENT = uuid.uuid4()
USER = uuid.uuid4()
ASSIGNMENT = uuid.uuid4()

_RUN_KEYS = (
    "actions",
    "acted",
    "completed_calls",
    "resumes",
    "resumed",
    "partial",
    "stop_reason",
    "lost_to_restarts",
    "run_id",
    "agent_id",
    "assignment_id",
    "parent_run_id",
    "work_item_ids",
    "workspace_ids",
    "participant_agent_ids",
    "personal_owner_ids",
)


class _Run:
    def __init__(self, *, actions: int, trigger_context: dict | None, stop_reason: str | None):
        self.id = uuid.uuid4()
        self.agent_id = AGENT
        self.user_id = USER
        self.assignment_id = ASSIGNMENT
        self.parent_run_id = None
        self.is_company_managed = False
        self.status = "completed"
        self.stop_reason = stop_reason
        self.trigger_context = trigger_context
        self.actions_taken = [{"tool": f"t{i}"} for i in range(actions)]
        self.frictions_undisposed = None


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt):
        return None

    async def commit(self):
        return None


def _publish_both(monkeypatch, run: _Run) -> dict[str, dict]:
    published: dict[str, dict] = {}

    async def fake_publish(name, data, *, event_id=None):
        published[name] = dict(data)
        return event_id

    async def fake_ids(run_id):
        return ["f1"]

    async def fake_kinds(run_id):
        return ["turn_resumed"]

    import app.core.database as database

    monkeypatch.setattr(platform_events, "publish", fake_publish)
    monkeypatch.setattr(frictions, "undisposed_of_run", fake_ids)
    monkeypatch.setattr(frictions, "undisposed_kinds_of_run", fake_kinds)
    monkeypatch.setattr(database, "async_session", lambda: _Session())

    async def go():
        assert await frictions.settle_run_frictions(run) == 1
        await assignment_engine.publish_run_event(run, "run.completed", reason="completed")

    asyncio.run(go())
    return published


def test_a_resumed_partial_run_says_its_counters_as_run_completed_does(monkeypatch):
    run = _Run(actions=35, trigger_context={"resumes": [{"completed_calls": 15}]}, stop_reason="waiting_on_tasks")
    published = _publish_both(monkeypatch, run)
    undisposed = published["run.completed_with_undisposed_frictions"]
    completed = published["run.completed"]
    assert undisposed["resumes"] == 1 and undisposed["resumed"] is True
    assert undisposed["completed_calls"] == 15
    assert undisposed["actions"] == 35 and undisposed["acted"] is True
    assert undisposed["stop_reason"] == "waiting_on_tasks" and undisposed["partial"] is True
    assert undisposed["lost_to_restarts"] is False
    assert {k: undisposed[k] for k in _RUN_KEYS} == {k: completed[k] for k in _RUN_KEYS}
    # The frictions keys stay its own.
    assert undisposed["reason"] == "undisposed_frictions" and undisposed["error"] is None
    assert undisposed["count"] == 1 and undisposed["friction_ids"] == ["f1"] and undisposed["kinds"] == ["turn_resumed"]


def test_a_never_resumed_complete_run_says_no_resume_and_its_call_count(monkeypatch):
    run = _Run(actions=7, trigger_context={}, stop_reason=None)
    published = _publish_both(monkeypatch, run)
    undisposed = published["run.completed_with_undisposed_frictions"]
    completed = published["run.completed"]
    assert undisposed["resumes"] == 0 and undisposed["resumed"] is False
    assert undisposed["partial"] is False and undisposed["stop_reason"] is None
    assert undisposed["actions"] == 7 and undisposed["acted"] is True
    assert {k: undisposed[k] for k in _RUN_KEYS} == {k: completed[k] for k in _RUN_KEYS}


def test_an_unreadable_run_still_raises_the_event_with_bare_run_keys(monkeypatch):
    run = _Run(actions=3, trigger_context={}, stop_reason=None)

    async def broken(*args, **kwargs):
        raise RuntimeError("store down")

    monkeypatch.setattr(assignment_engine, "run_event_data", broken)
    published = _publish_both(monkeypatch, run)
    undisposed = published["run.completed_with_undisposed_frictions"]
    assert undisposed["run_id"] == str(run.id) and undisposed["count"] == 1
    assert undisposed["reason"] == "undisposed_frictions"
