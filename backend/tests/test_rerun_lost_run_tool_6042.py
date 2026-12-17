# SPDX-License-Identifier: Apache-2.0

"""#6042: an agent re-runs a lost run and reads the event queue setting.

``rerun_lost_run`` (group ``health_orchestrator``) replays one lost run through ``lost_runs.rerun``, the
Platform Health page's re-run: for an administrator's agent or one acting for the manager of the run's
assignment, once (the second call answers "not lost any more"), audited. ``get_platform_health`` reports the
effective ``integration_event_queue_enabled``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.builtin_tools import health_orchestrator
from app.services.builtin_tools.health_orchestrator import TOOL_NAMES, build_health_orchestrator_tools
from app.services.mcp_tool_metadata import annotations_read_from_name, tool_annotations
from app.services.tool_classification import classify_tool_name


class _Db:
    def __init__(self, rows: dict[Any, Any]) -> None:
        self.rows = rows
        self.commits = 0

    async def get(self, _model: Any, key: Any) -> Any:
        return self.rows.get(key)

    async def commit(self) -> None:
        self.commits += 1


def _session(db: _Db) -> Callable[[], AbstractAsyncContextManager[_Db]]:
    @asynccontextmanager
    async def _open() -> AsyncIterator[_Db]:
        yield db

    return _open


async def _call(executor: Any, name: str, **kwargs: Any) -> str:
    answer = await executor._handlers[name](**kwargs)
    assert isinstance(answer, str)
    return answer


def _suppressed_run(assignment_id: uuid.UUID) -> SimpleNamespace:
    # A pushed delivery the overlap guard dropped behind a started run, the queue off (#5934).
    return SimpleNamespace(
        id=uuid.uuid4(),
        assignment_id=assignment_id,
        stop_reason="overlap_suppressed",
        trigger_context={"type": "webhook"},
        trigger_payload={"event": "simulation.finished"},
    )


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The tool's collaborators: the database, ``lost_runs.rerun`` (idempotent like the engine's), the audit
    log and the manager check, all recorded."""
    import app.core.database as database
    import app.services.audit as audit
    import app.services.health.cycle_access as cycle_access
    import app.services.lost_runs as lost_runs

    state: dict[str, Any] = {"reruns": [], "audits": [], "managed": set()}

    async def _rerun(_db: Any, run_id: str) -> str | None:
        run = _db.rows.get(uuid.UUID(run_id))
        if run is None or run.trigger_context.get("requeued_as"):
            return None
        fresh = str(uuid.uuid4())
        run.trigger_context["requeued_as"] = fresh
        state["reruns"].append((run_id, run.trigger_payload))
        return fresh

    async def _log_audit(_db: Any, **kwargs: Any) -> None:
        state["audits"].append(kwargs)

    async def _resolve(
        _db: Any, user: Any, _groups: Any, target_type: str, target_id: Any, *, is_admin: bool | None = None
    ) -> SimpleNamespace:
        assert target_type == "assignment" and is_admin is False
        return SimpleNamespace(can_manage=(user.id, target_id) in state["managed"])

    async def _groups(_db: Any, _user: Any) -> list[str]:
        return []

    def _install(db: _Db) -> None:
        monkeypatch.setattr(database, "async_session", _session(db))

    monkeypatch.setattr(lost_runs, "rerun", _rerun)
    monkeypatch.setattr(audit, "log_audit", _log_audit)
    monkeypatch.setattr(cycle_access, "resolve_target", _resolve)
    monkeypatch.setattr(health_orchestrator, "_group_ids", _groups)
    state["install"] = _install
    return state


def test_the_tool_is_offered_in_chats_and_runs_and_annotated_as_an_additive_write() -> None:
    assert "rerun_lost_run" in TOOL_NAMES
    for allow in (True, False):
        definitions, executor = build_health_orchestrator_tools("", allow_requests=allow)
        assert "rerun_lost_run" in {d.name for d in definitions}
        assert "rerun_lost_run" in executor.tool_names
    assert classify_tool_name("rerun_lost_run")[0] == "write"
    assert annotations_read_from_name("rerun_lost_run")
    annotations = tool_annotations("rerun_lost_run")
    assert annotations["readOnlyHint"] is False and annotations["destructiveHint"] is False


@pytest.mark.asyncio
async def test_the_manager_of_the_assignment_reruns_a_suppressed_delivery_once_audited(wired: dict[str, Any]) -> None:
    user = SimpleNamespace(id=uuid.uuid4(), is_active=True, is_admin=False)
    assignment_id = uuid.uuid4()
    run = _suppressed_run(assignment_id)
    db = _Db({user.id: user, run.id: run})
    wired["install"](db)
    wired["managed"].add((user.id, assignment_id))
    _defs, executor = build_health_orchestrator_tools(str(user.id), allow_requests=False)

    first = await _call(executor, "rerun_lost_run", run_id=str(run.id))
    assert f"Lost run {run.id} re-run once as run {run.trigger_context['requeued_as']}" in first
    assert wired["reruns"] == [(str(run.id), {"event": "simulation.finished"})]
    (entry,) = wired["audits"]
    assert entry["user"] is user and entry["action"] == "rerun" and entry["entity_type"] == "assignment_run"
    assert entry["details"]["rerun_as"] == run.trigger_context["requeued_as"]
    assert db.commits == 1

    second = await _call(executor, "rerun_lost_run", run_id=str(run.id))
    assert second == health_orchestrator._NOT_LOST
    assert len(wired["reruns"]) == 1 and len(wired["audits"]) == 1 and db.commits == 1


@pytest.mark.asyncio
async def test_an_administrators_agent_reruns_any_lost_run(wired: dict[str, Any]) -> None:
    admin = SimpleNamespace(id=uuid.uuid4(), is_active=True, is_admin=True)
    run = _suppressed_run(uuid.uuid4())
    wired["install"](_Db({admin.id: admin, run.id: run}))
    _defs, executor = build_health_orchestrator_tools(str(admin.id))
    assert "re-run once" in await _call(executor, "rerun_lost_run", run_id=str(run.id))
    assert len(wired["reruns"]) == 1


@pytest.mark.asyncio
async def test_a_person_who_neither_administers_nor_manages_the_assignment_is_refused(wired: dict[str, Any]) -> None:
    user = SimpleNamespace(id=uuid.uuid4(), is_active=True, is_admin=False)
    run = _suppressed_run(uuid.uuid4())
    wired["install"](_Db({user.id: user, run.id: run}))
    _defs, executor = build_health_orchestrator_tools(str(user.id))
    assert await _call(executor, "rerun_lost_run", run_id=str(run.id)) == health_orchestrator._NO_LOST_RUN
    assert wired["reruns"] == [] and wired["audits"] == []


@pytest.mark.asyncio
async def test_nobody_unknown_runs_and_bad_ids_rerun_nothing(wired: dict[str, Any]) -> None:
    user = SimpleNamespace(id=uuid.uuid4(), is_active=True, is_admin=True)
    wired["install"](_Db({user.id: user}))
    _defs, executor = build_health_orchestrator_tools(str(user.id))
    assert "must be a run id" in await _call(executor, "rerun_lost_run", run_id="not-a-uuid")
    assert await _call(executor, "rerun_lost_run", run_id=str(uuid.uuid4())) == health_orchestrator._NO_LOST_RUN
    _defs, nobody = build_health_orchestrator_tools(None)
    assert "signed-in person" in await _call(nobody, "rerun_lost_run", run_id=str(uuid.uuid4()))
    assert wired["reruns"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_the_page_read_reports_the_event_queue_setting(monkeypatch: pytest.MonkeyPatch, queued: bool) -> None:
    import app.api.v1.platform_health_findings as page
    import app.core.database as database
    from app.core.config import settings

    user = SimpleNamespace(id=uuid.uuid4(), is_active=True, is_admin=False)

    async def _overview(*, user: Any, db: Any) -> SimpleNamespace:
        return SimpleNamespace(scope="managed", overall=100, modules=[])

    async def _findings(**_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(total=0, items=[])

    monkeypatch.setattr(database, "async_session", _session(_Db({user.id: user})))
    monkeypatch.setattr(page, "health_overview", _overview)
    monkeypatch.setattr(page, "list_health_findings", _findings)
    monkeypatch.setattr(settings, "integration_event_queue_enabled", queued)
    _defs, executor = build_health_orchestrator_tools(str(user.id))
    answer = await _call(executor, "get_platform_health")
    assert f'"integration_event_queue_enabled": {"true" if queued else "false"}' in answer
