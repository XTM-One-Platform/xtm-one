"""An assignment run collects task results as a chat does (#6383).

The chat path gave ``build_sub_agent_tools`` a session store, so
``collect_task_results``, ``read_collected`` and ``clear_collected`` existed in
chat only; an assignment run passed none, every ``*_from_collected`` write
refused and a built-in orchestrator driven by a work item wrote nothing.

These tests pin: the assignment engine hands its run store to both the
background-task tools and the agent loop; the run store is persisted under the
run id; the three tools are built from that store; a run collects tasks of the
acting user (an earlier run's task by full id included) and never another
user's task.
"""

from __future__ import annotations

import ast
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.services import sub_agent
from app.services.builtin_tools import build_sub_agent_tools
from app.tools.agent_loop import _resolve_session_reference

_ENGINE = Path(__file__).resolve().parents[1] / "app" / "services" / "assignment_engine.py"
_COLLECT_TOOLS = {"collect_task_results", "read_collected", "clear_collected"}


def _engine_calls(name: str) -> list[ast.Call]:
    tree = ast.parse(_ENGINE.read_text(encoding="utf-8"))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (getattr(node.func, "id", None) == name or getattr(node.func, "attr", None) == name)
    ]


def _keywords(call: ast.Call) -> dict[str, str]:
    return {kw.arg: ast.unparse(kw.value) for kw in call.keywords if kw.arg}


def test_the_engine_gives_its_run_store_to_the_background_task_tools() -> None:
    calls = _engine_calls("build_sub_agent_tools")
    assert calls, "the assignment engine no longer builds the background-task tools"
    for call in calls:
        kw = _keywords(call)
        assert kw.get("session_vars") == "_run_session_vars", ast.unparse(call)
        assert kw.get("session_persist") == "_persist_run_session_vars", ast.unparse(call)


def test_the_engine_gives_its_run_store_to_the_agent_loop() -> None:
    loops = [c for c in _engine_calls("dict") if "messages" in _keywords(c) and "executor" in _keywords(c)]
    assert loops, "the assignment engine's loop_kwargs dict was not found"
    for call in loops:
        assert _keywords(call).get("session_vars") == "_run_session_vars", ast.unparse(call)


def _build(user_id: str, session_vars: dict[str, Any] | None) -> Any:
    agent = SimpleNamespace(id=uuid.uuid4(), name="Rule Converter", slug="rule-converter", handover_types={})
    result = build_sub_agent_tools(
        MagicMock(),
        user_id=user_id,
        parent_agent_id=str(uuid.uuid4()),
        handover_agents=[agent],
        parent_run_id=str(uuid.uuid4()),
        session_vars=session_vars,
        session_persist=AsyncMock(),
    )
    assert result is not None
    return result


def test_an_assignment_run_with_a_delegate_handover_holds_the_three_tools() -> None:
    defs, _executor = _build(str(uuid.uuid4()), {})
    names = {d.name for d in defs}
    assert names >= _COLLECT_TOOLS


def test_without_a_store_the_three_tools_are_not_built() -> None:
    defs, _executor = _build(str(uuid.uuid4()), None)
    assert not (_COLLECT_TOOLS & {d.name for d in defs})


class _Tasks:
    """A fake ``async_session`` over task rows, filtering as the query does."""

    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows

    def __call__(self) -> _Tasks:
        return self

    async def __aenter__(self) -> _Tasks:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, stmt: Any) -> Any:
        values = set(stmt.compile().params.values())
        found = [
            row
            for row in self.rows
            if row.id in values
            and row.status in values
            and (not any(isinstance(v, uuid.UUID) and v != row.id for v in values) or row.user_id in values)
        ]
        return SimpleNamespace(scalar_one_or_none=lambda: found[0] if found else None)


def _task(user: uuid.UUID, rules: list[dict[str, Any]]) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), user_id=user, status="completed", result=json.dumps({"rules": rules}))


async def test_a_run_collects_its_tasks_and_an_earlier_runs_and_never_another_users() -> None:
    me, other = uuid.uuid4(), uuid.uuid4()
    this_run = _task(me, [{"name": "r1"}, {"name": "r2"}])
    earlier_run = _task(me, [{"name": "r3"}, {"name": "r4"}])
    foreign = _task(other, [{"name": "x1"}])
    store: dict[str, Any] = {}
    _defs, executor = _build(str(me), store)
    collect = executor._handlers["collect_task_results"]

    with patch("app.core.database.async_session", _Tasks([this_run, earlier_run, foreign])):
        out = await collect(f"{this_run.id},{earlier_run.id}", output_key="rules", item_key="rules")
        names = {item["name"] for item in store["$collected"]["rules"].values()}
        assert names == {"r1", "r2", "r3", "r4"}, out
        # A *_from_collected write reads every item through the placeholder.
        resolved, whole, value = _resolve_session_reference("$collected", store)
        assert resolved and whole
        assert len(value["rules"]) == 4

        foreign_store: dict[str, Any] = {}
        _defs, foreign_exec = _build(str(me), foreign_store)
        out = await foreign_exec._handlers["collect_task_results"](str(foreign.id))
    assert "$collected" not in foreign_store
    assert "No items" in out


async def test_get_task_result_by_id_reads_only_the_named_users_task() -> None:
    me, other = uuid.uuid4(), uuid.uuid4()
    mine = _task(me, [{"name": "r1"}])
    with patch("app.core.database.async_session", _Tasks([mine])):
        assert await sub_agent.get_task_result_by_id(str(mine.id), user_id=str(me)) == mine.result
        assert await sub_agent.get_task_result_by_id(str(mine.id), user_id=str(other)) is None
        assert await sub_agent.get_task_result_by_id(str(mine.id), user_id="not-a-uuid") is None


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)


async def test_the_run_store_survives_a_resume_under_its_run_id_and_is_cleared_empty(monkeypatch: Any) -> None:
    from app.core import redis as core_redis
    from app.services import agent_chat

    redis = _Redis()
    monkeypatch.setattr(core_redis, "redis_client", AsyncMock(return_value=redis))
    run_id = str(uuid.uuid4())
    collected = {"$collected": {"rules": {"_item_0": {"name": "r1"}}}}

    await agent_chat.save_run_session_vars(run_id, collected)
    [key] = redis.values
    assert key.endswith(run_id) and ":run:" in key
    # The resumed attempt of the same run reads it back; another run does not.
    assert await agent_chat.load_run_session_vars(run_id) == collected
    assert await agent_chat.load_run_session_vars(str(uuid.uuid4())) == {}

    await agent_chat.save_run_session_vars(run_id, {})
    assert redis.values == {}
