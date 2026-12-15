"""A one-off scheduled from a chat works in that chat's sandbox workspace (#3126).

The run of an instruction one-off has no conversation of its own: without the
inherited source it opened an empty workspace keyed on its run, so a file the
chat wrote (a script, a prompt) was unreachable. Here: the scope, the store
(read and write through the same workspace), the copies a run schedules, the
warning at schedule time, and the runner wiring.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.services import scheduled_work_items as swi
from app.services.builtin_tools import build_scheduling_tools
from app.services.sandbox_workspace.manifest import Limits
from app.services.sandbox_workspace.session import WorkspaceSession
from app.services.sandbox_workspace.store import (MemoryWorkspaceStore,
                                                  WorkspaceScope,
                                                  inherited_conversation,
                                                  inherited_conversation_id)

APP_DIR = Path(__file__).resolve().parents[1] / "app"


def _limits() -> Limits:
    return Limits(quota_bytes=1024 * 1024, max_files=50)


def test_a_run_inside_an_inherited_conversation_is_scoped_on_that_conversation():
    user, conversation, run = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with inherited_conversation(conversation):
        scope = WorkspaceScope.build(user_id=user, assignment_run_id=run)
    assert scope == WorkspaceScope(user_id=user, conversation_id=conversation)
    # Outside the block, the run keeps a workspace of its own, as before.
    assert WorkspaceScope.build(user_id=user, assignment_run_id=run) == WorkspaceScope(
        user_id=user, assignment_run_id=run
    )


def test_an_explicit_conversation_wins_over_the_inherited_one():
    user, own, inherited = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with inherited_conversation(inherited):
        scope = WorkspaceScope.build(user_id=user, conversation_id=own)
    assert scope.conversation_id == own


def test_no_source_conversation_changes_nothing():
    user, run = uuid.uuid4(), uuid.uuid4()
    with inherited_conversation(None):
        assert inherited_conversation_id() is None
        assert WorkspaceScope.build(user_id=user, assignment_run_id=run).assignment_run_id == run


@pytest.mark.asyncio
async def test_the_inherited_conversation_reaches_the_tasks_the_turn_starts_and_ends_with_it():
    conversation = uuid.uuid4()

    async def _in_a_task():
        return inherited_conversation_id()

    with inherited_conversation(conversation):
        assert await asyncio.create_task(_in_a_task()) == conversation
    assert inherited_conversation_id() is None


@pytest.mark.asyncio
async def test_the_one_off_reads_what_the_chat_wrote_and_the_chat_reads_what_it_wrote():
    store = MemoryWorkspaceStore()
    user, conversation, run = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    chat = WorkspaceSession(WorkspaceScope(user_id=user, conversation_id=conversation), store=store, limits=_limits())
    await chat.put_bytes("review/script.md", b"acts 10-14")

    with inherited_conversation(conversation):
        one_off = WorkspaceSession(
            WorkspaceScope.build(user_id=user, assignment_run_id=run), store=store, limits=_limits()
        )
        entries = await one_off.entries()
        assert "review/script.md" in entries
        _, data = await one_off.read_entry(entries["review/script.md"])
        assert data == b"acts 10-14"
        await one_off.put_bytes("review/recording-log.md", b"take 1")

    again = WorkspaceSession(WorkspaceScope(user_id=user, conversation_id=conversation), store=store, limits=_limits())
    assert "review/recording-log.md" in await again.entries()
    # One workspace, not two.
    assert len(store.records) == 1


@pytest.mark.asyncio
async def test_another_persons_conversation_is_still_refused():
    from app.services.sandbox_workspace.session import \
        WorkspaceUnavailableError

    store = MemoryWorkspaceStore()
    owner, other, conversation = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    chat = WorkspaceSession(WorkspaceScope(user_id=owner, conversation_id=conversation), store=store, limits=_limits())
    await chat.put_bytes("secret.md", b"x")
    with inherited_conversation(conversation):
        intruder = WorkspaceSession(
            WorkspaceScope.build(user_id=other, assignment_run_id=uuid.uuid4()), store=store, limits=_limits()
        )
        with pytest.raises(WorkspaceUnavailableError):
            await intruder.entries()


async def _schedule(monkeypatch, *, conversation_id=None, prompt="Record the demo"):
    monkeypatch.setattr(swi, "scheduling_enabled", lambda: True)
    monkeypatch.setattr(swi.settings, "scheduled_work_item_max_horizon_days", 36500)
    captured: dict = {}

    async def _no_tz(_user_id):
        return None

    async def _create(**kwargs):
        captured.update(kwargs)
        return {
            "id": str(uuid.uuid4()),
            "title": kwargs["title"],
            "due_at": kwargs["due"].at.isoformat(),
            "scheduled": {},
        }

    monkeypatch.setattr("app.services.builtin_tools.scheduling._timezone", _no_tz)
    monkeypatch.setattr(swi, "create_scheduled_work_item", _create)
    _, executor = build_scheduling_tools(
        user_id=str(uuid.uuid4()), agent_id=str(uuid.uuid4()), agent_name="Assistant", conversation_id=conversation_id
    )
    answer = await executor.handler("schedule_work_item")(
        title="Record", due_at="2030-01-11T17:00:00+01:00", mode="instruction", prompt=prompt
    )
    return answer, captured


@pytest.mark.asyncio
async def test_a_copy_a_one_offs_run_schedules_keeps_the_source_conversation(monkeypatch):
    conversation = uuid.uuid4()
    with inherited_conversation(conversation):
        _, captured = await _schedule(monkeypatch)
    assert captured["conversation_id"] == str(conversation)


@pytest.mark.asyncio
async def test_scheduling_from_a_chat_keeps_the_chat_and_warns_about_nothing(monkeypatch):
    conversation = str(uuid.uuid4())
    answer, captured = await _schedule(
        monkeypatch, conversation_id=conversation, prompt="Follow workspace/review/script.md"
    )
    assert captured["conversation_id"] == conversation
    assert "Warning" not in answer


@pytest.mark.asyncio
async def test_a_one_off_with_no_source_naming_a_workspace_path_is_warned(monkeypatch):
    answer, captured = await _schedule(monkeypatch, prompt="Follow workspace/review/script.md, acts 10-14")
    assert captured["conversation_id"] is None
    assert "Warning: the prompt names workspace/review/script.md" in answer
    assert "empty sandbox workspace" in answer


def test_the_warning_is_for_instructions_naming_a_workspace_path_only():
    assert swi.unreachable_workspace_warning({"mode": "exact", "tool": "x"}, conversation_id=None) is None
    assert swi.unreachable_workspace_warning({"mode": "instruction", "prompt": "no path"}, conversation_id=None) is None
    assert (
        swi.unreachable_workspace_warning(
            {"mode": "instruction", "prompt": "workspace/a.md"}, conversation_id=str(uuid.uuid4())
        )
        is None
    )


@pytest.mark.asyncio
async def test_the_source_conversation_must_still_exist_and_be_the_persons():
    from app.services.scheduled_work_item_runner import _source_conversation

    item = SimpleNamespace(conversation_id=None, user_id=uuid.uuid4())
    assert await _source_conversation(None, item) is None

    found = uuid.uuid4()

    class _Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class _Db:
        def __init__(self, value):
            self.value = value
            self.statements = []

        async def execute(self, statement):
            self.statements.append(statement)
            return _Result(self.value)

    db = _Db(found)
    item = SimpleNamespace(conversation_id=found, user_id=uuid.uuid4())
    assert await _source_conversation(db, item) == found
    compiled = str(db.statements[0])
    assert "conversations.user_id" in compiled
    assert await _source_conversation(_Db(None), item) is None


def test_the_runner_runs_the_instruction_turn_in_the_source_conversations_workspace():
    source = (APP_DIR / "services" / "scheduled_work_item_runner.py").read_text(encoding="utf-8")
    body = source.split("async def _execute_instruction_body(", 1)[1]
    assert body.index("inherited_conversation(source_conversation)") < body.index("run_agent_chat(")
