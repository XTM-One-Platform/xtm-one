"""A resumed run keeps the OpenCTI draft its lost attempt worked in (#4036).

The draft a run selects (``use_opencti_draft``) or creates lives in the request
headers of its tool build, mirrored into the run's ``scope_headers``. A run's
checkpoint used to keep its transcript alone, so the attempt that resumed it
built its tools with no draft and the autonomous draft gate opened a new, empty
``XTM One Draft - <date>`` on the first change: writes split across two drafts.

The checkpoint now keeps the write contexts of the scope
(``integrations.base.persisted_run_scope``); the resumed attempt restores them
(``restore_run_scope``) before it builds its tools, and a restored draft OpenCTI
rejects is refused, never replaced on its own.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from app.integrations.base import (RUN_CONTEXT_LOST, RUN_CONTEXT_RESTORED,
                                   persisted_run_scope, restore_run_scope)
from app.integrations.providers.opencti import build_tools
from app.integrations.providers.opencti.draft_scope import DRAFT_HEADER
from app.llm.base import ChatMessage
from app.services import background_checkpoint
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://octi.test||static-token"
DRAFT_LOCKED = {
    "errors": [
        {
            "message": "Cannot execute request in a draft that is not in an open state",
            "extensions": {"code": "DRAFT_LOCKED"},
        }
    ],
    "data": None,
}


def _resp(url: str, body: Any, status: int) -> httpx.Response:
    return httpx.Response(status, json=body, request=httpx.Request("POST", url))


Answer = Callable[[dict[str, str], str], tuple[Any, int]]


async def _drive(
    executor: CallableToolExecutor, calls: list[tuple[str, dict[str, Any]]], answer: Answer
) -> tuple[list[tuple[str | None, str]], list[str]]:
    """Run the tool calls; return (draft header, query) per request sent, and the results."""
    sent: list[tuple[str | None, str]] = []

    async def _fake(self: Any, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers = kwargs.get("headers") or {}
        query = (kwargs.get("json") or {}).get("query", "")
        sent.append((headers.get(DRAFT_HEADER), query))
        body, status = answer(headers, query)
        return _resp(url, body, status)

    results: list[str] = []
    with patch.object(httpx.AsyncClient, "request", _fake):
        for name, arguments in calls:
            result = await executor.execute_tool(ToolCall(id=name, name=name, arguments=arguments))
            results.append(str(result.content))
    return sent, results


def _open_drafts(*open_ids: str) -> Answer:
    def answer(headers: dict[str, str], query: str) -> tuple[Any, int]:
        draft = headers.get(DRAFT_HEADER)
        if draft and draft not in open_ids:
            return DRAFT_LOCKED, 500
        if "draftWorkspaceAdd" in query:
            return {"data": {"draftWorkspaceAdd": {"id": "draft-new"}}}, 200
        if "draftWorkspace(" in query:
            return {"data": {"draftWorkspace": {"id": "draft-D", "name": "case", "draft_status": "open"}}}, 200
        if "labels(" in query or "FindLabel" in query:
            return {"data": {"labels": {"edges": [{"node": {"id": "l1", "value": "apt"}}]}}}, 200
        if "RefTarget" in query:
            target = {"id": "x", "entity_type": "Report", "parent_types": ["Stix-Core-Object"]}
            return {"data": {"stixObjectOrStixRelationship": target}}, 200
        if "AddLabel" in query:
            return {"data": {"stixCoreObjectEdit": {"relationAdd": {"id": "r1"}}}}, 200
        return {"data": {}}, 200

    return answer


async def _lost_attempt_scope() -> dict[str, str]:
    """The scope a first attempt checkpoints after ``use_opencti_draft(draft-D)``."""
    run_scope: dict[str, str] = {}
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, scope_headers=run_scope, autonomous=True)
    await _drive(executor, [("use_opencti_draft", {"draft_id": "draft-D"})], _open_drafts("draft-D"))
    assert run_scope.get(DRAFT_HEADER) == "draft-D"
    # What the checkpoint writes, through JSON as Redis keeps it.
    kept: dict[str, str] = json.loads(json.dumps(persisted_run_scope(run_scope)))
    return kept


def _resumed_executor(saved: dict[str, str] | None) -> tuple[CallableToolExecutor, dict[str, str]]:
    scope: dict[str, str] = {}
    restore_run_scope(scope, saved)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor, scope_headers=scope, autonomous=True)
    return executor, scope


# ── The scope kept and restored ──────────────────────────────────────────


def test_only_write_contexts_are_kept_with_the_checkpoint() -> None:
    scope = {DRAFT_HEADER: "draft-D", "Authorization": "Bearer secret", "x-other": "kept out"}
    assert persisted_run_scope(scope) == {DRAFT_HEADER: "draft-D"}
    assert persisted_run_scope({RUN_CONTEXT_LOST: "draft-L"}) == {RUN_CONTEXT_LOST: "draft-L"}
    assert persisted_run_scope(None) == {}


def test_nothing_saved_restores_nothing() -> None:
    scope: dict[str, str] = {}
    assert restore_run_scope(scope, None) == {}
    assert restore_run_scope(scope, {}) == {}
    assert scope == {}


def test_a_restored_scope_is_marked_restored() -> None:
    scope: dict[str, str] = {}
    restore_run_scope(scope, {DRAFT_HEADER: "draft-D"})
    assert scope == {DRAFT_HEADER: "draft-D", RUN_CONTEXT_RESTORED: "1"}


# ── The resumed attempt ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resumed_run_writes_in_its_draft_and_creates_none() -> None:
    saved = await _lost_attempt_scope()
    executor, scope = _resumed_executor(saved)
    sent, results = await _drive(
        executor,
        [("add_opencti_label", {"entity_id": "x", "label_name": "apt"})],
        _open_drafts("draft-D"),
    )
    assert not any("draftWorkspaceAdd" in q for _d, q in sent), results
    mutations = [d for d, q in sent if "AddLabel" in q or "relationAdd" in q]
    assert mutations and all(d == "draft-D" for d in mutations), sent
    assert scope[DRAFT_HEADER] == "draft-D"
    # The restored draft is the run's own: it may still select another one.
    assert "use_opencti_draft" in executor.tool_names


@pytest.mark.asyncio
async def test_resumed_run_whose_draft_was_deleted_is_refused_not_moved() -> None:
    saved = await _lost_attempt_scope()
    executor, _scope = _resumed_executor(saved)
    sent, results = await _drive(
        executor,
        [
            ("add_opencti_label", {"entity_id": "x", "label_name": "apt"}),
            ("add_opencti_label", {"entity_id": "x", "label_name": "apt"}),
        ],
        _open_drafts(),  # draft-D is gone
    )
    assert not any("draftWorkspaceAdd" in q for _d, q in sent), results
    assert "no longer usable" in results[0]
    assert "draft-D" in results[1] and "no longer usable" in results[1], results[1]
    assert not any(d is None or d == "" for d, q in sent if "AddLabel" in q), "never written live"


@pytest.mark.asyncio
async def test_resumed_run_may_select_another_draft_after_a_refusal() -> None:
    saved = await _lost_attempt_scope()
    executor, scope = _resumed_executor(saved)
    sent, results = await _drive(
        executor,
        [
            ("add_opencti_label", {"entity_id": "x", "label_name": "apt"}),
            ("create_opencti_draft", {"name": "again"}),
            ("add_opencti_label", {"entity_id": "x", "label_name": "apt"}),
        ],
        _open_drafts("draft-new"),
    )
    assert "draft-new" in results[1]
    labels = [d for d, q in sent if "AddLabel" in q]
    assert labels and labels[-1] == "draft-new"
    assert RUN_CONTEXT_RESTORED not in scope


@pytest.mark.asyncio
async def test_run_that_never_selected_a_draft_still_auto_creates_one() -> None:
    executor, _scope = _resumed_executor(None)
    sent, _results = await _drive(
        executor,
        [("add_opencti_label", {"entity_id": "x", "label_name": "apt"})],
        _open_drafts("draft-new"),
    )
    assert sum(1 for _d, q in sent if "draftWorkspaceAdd" in q) == 1
    assert [d for d, q in sent if "AddLabel" in q] == ["draft-new"]


# ── The checkpoint ───────────────────────────────────────────────────────


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)


@pytest.mark.asyncio
async def test_checkpoint_round_trips_the_run_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeRedis()

    async def _client() -> _FakeRedis:
        return fake

    monkeypatch.setattr(background_checkpoint, "_redis", _client)
    task_id = uuid.uuid4()
    checkpoint = background_checkpoint.TaskCheckpoint(task_id)
    checkpoint.run_scope = {DRAFT_HEADER: "draft-D", "Authorization": "Bearer secret"}
    await checkpoint._write([])
    stored = json.loads(next(iter(fake.store.values())))
    assert stored[background_checkpoint.RUN_SCOPE_KEY] == {DRAFT_HEADER: "draft-D"}
    replay = await background_checkpoint.load_task_replay(task_id)
    assert replay.run_scope == {DRAFT_HEADER: "draft-D"}


@pytest.mark.asyncio
async def test_assignment_run_checkpoint_round_trips_the_run_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """An assignment run's checkpoint keeps its draft too, and its resume writes there (#4265)."""
    from app.services import assignment_run_resume

    fake = _FakeRedis()

    async def _client() -> _FakeRedis:
        return fake

    monkeypatch.setattr(background_checkpoint, "_redis", _client)
    run_id = uuid.uuid4()
    checkpoint = assignment_run_resume.checkpoint_for(run_id, replay=None, attempt=1)
    assert isinstance(checkpoint, assignment_run_resume.RunCheckpoint)
    # The scope the engine hands the checkpoint after the run selected its draft.
    checkpoint.run_scope = await _lost_attempt_scope() | {"Authorization": "Bearer secret"}
    await checkpoint._write([])
    stored = json.loads(fake.store[background_checkpoint.checkpoint_key(assignment_run_resume.checkpoint_id(run_id))])
    assert stored[background_checkpoint.RUN_SCOPE_KEY] == {DRAFT_HEADER: "draft-D"}
    assert "Bearer secret" not in json.dumps(stored)

    replay = await assignment_run_resume.load_replay(run_id)
    assert replay.run_scope == {DRAFT_HEADER: "draft-D"}
    # The resumed attempt starts in draft-D: its first gated write goes there, no draft is created.
    executor, scope = _resumed_executor(replay.run_scope)
    sent, results = await _drive(
        executor,
        [("add_opencti_label", {"entity_id": "x", "label_name": "apt"})],
        _open_drafts("draft-D"),
    )
    assert not any("draftWorkspaceAdd" in q for _d, q in sent), results
    assert [d for d, q in sent if "AddLabel" in q] == ["draft-D"]
    assert scope[DRAFT_HEADER] == "draft-D"


@pytest.mark.asyncio
async def test_assignment_run_checkpoint_keeps_its_place_and_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sharing the task's payload keeps what a run's checkpoint stored before #4265."""
    from app.services import assignment_run_resume

    fake = _FakeRedis()

    async def _client() -> _FakeRedis:
        return fake

    monkeypatch.setattr(background_checkpoint, "_redis", _client)
    run_id = uuid.uuid4()
    checkpoint = assignment_run_resume.checkpoint_for(run_id, replay=None, attempt=2)
    await checkpoint._write([])
    stored = json.loads(next(iter(fake.store.values())))
    assert stored["turn_id"] == "attempt-2"
    assert stored["place"] is None
    assert stored[background_checkpoint.COMPLETED_CALLS_KEY] == 0
    assert stored[background_checkpoint.RUN_SCOPE_KEY] == {}
    assert stored["entries"] == []


def test_resume_note_names_the_restored_draft() -> None:
    note = ChatMessage(role="assistant", content="[Resumed: replayed above.]")
    named = background_checkpoint._with_scope_line(note, {DRAFT_HEADER: "draft-D"})
    assert named is not None
    assert "opencti-draft-id = draft-D" in str(named.content)
    assert str(named.content).endswith("]")
    lost = background_checkpoint._with_scope_line(note, {RUN_CONTEXT_LOST: "draft-L"})
    assert lost is not None
    assert "had lost its write context draft-L" in str(lost.content)
    assert background_checkpoint._with_scope_line(note, None) is note
